# Patchwork-Use Architecture & Protocol Specification

This document describes the **`v0.1.4` Composable Middle-Layer Execution Runtime** — including the downstream Service Provider Interface (`patchwork_use.spi`, see [SPI.md](SPI.md)), the unified `ActionGateway` narrow waist with strict cross-process multi-resource leases (`CrossProcessLeaseStore` & `ActionIntent.resources`), explicit 4-state `execution_mode` (`simulated` / `executed` / `verified` / `blocked`), the thin 8-verb `PatchworkRuntime` public SDK facade, the 5-layer heterogeneous multimodal pipeline (with centered `Δz` transition memory in `GeminiEmbedding2Memory`), durable SQLite WAL `TaskEngine` with default closed-loop handlers (`bind_default_task_handlers`), provider-agnostic `CapabilityRouter`, `AdaptiveFrameRouter` + 3-channel `InterruptionController`, Verified Skill Compiler & 4-layer memory, the 4-state Arbitrator FSM, `gemini-4-live` WebSocket protocol notes, and the `patchwork.incident_bundle/v2` four-signal evidence schema. See [REVIEW-RETROSPECTIVE-v0.1.2.md](REVIEW-RETROSPECTIVE-v0.1.2.md) for an honest architectural audit of shipped vs. deferred pieces.

---

## 1. Five-Layer Pipeline Overview

Patchwork-Use separates perception, routing, memory, grounding, and actuation into decoupled layers so each model operates in its sweet spot with **0 GB local VRAM** by default.

```mermaid
flowchart LR
    subgraph L0["Layer 0: Capture & Time-Slice Bus"]
        CAP["PerMonitorV2 HWND / mss Capture"] --> ENC["ffmpeg 1280x720@5fps<br/>(h264_amf / h264_nvenc / libx264)"]
        ENC --> CLIP["Rolling 15-60s clip_NNN.mp4"]
        SIG["App Logs + Telemetry + Read-Only DB Diff"] --> TSP["TimeSlicePacket [t_start, t_end]"]
        CLIP --> TSP
    end

    subgraph CLOUD["4-Tier Cloud Core (Free-First -> Paid Fallback)"]
        L1A["Layer 1A: gemini-decision-2<br/>Single-Frame Typed Router (~812ms)"]
        L1B["Layer 1B: gemini-decision-2<br/>Batch Video QA (15-100+ checks / 1 prefill)"]
        L2["Layer 2: gemini-4-live<br/>Persistent Proactive Video WS"]
        L3["Layer 3: gemini-embedding-2<br/>768-D MRL Video Memory (SQLite)"]
        L4["Layer 4: Multi-Tier L4 Grounding Ladder<br/>SoMGrid (10K/Unlim) -> Pool -> Local"]
    end

    subgraph CTRL["Layer 5: Control, Safety & Evidence"]
        ARB["Arbitrator FSM + InputMutex + KillSwitch + CostGuard"]
        ACT["SkillAdapter (Win32/UIA · HTTP RPC · Playwright · ADB)"]
        INC["patchwork.incident_bundle/v2"]
    end

    CAP --> L1A
    CAP --> L2
    TSP --> L1B
    TSP --> L3
    L1A --> ARB
    L2 <-->|"NON_BLOCKING tools"| ARB
    L3 -->|"cosine >= 0.96 StuckLoop"| ARB
    ARB --> L4
    L4 --> ACT
    ARB --> ACT
    L1B --> INC
    ARB --> INC
```

### Layer-by-Layer Contracts

1. **Layer 0 — Capture & Time-Slice Bus**
   - Captures the target window at native resolution using DPI-aware (`PerMonitorV2`) HWND capture or `mss` / DXGI (`dxcam`).
   - Pipes raw frames into `ffmpeg` downsampled to `1280x720 @ 5fps`, preferring hardware encoders (`h264_amf`, `h264_nvenc`) with automatic `libx264` fallback.
   - Emits rolling `15–60s` MP4 clips and binds each clip to a `TimeSlicePacket` over the monotonic interval `[t_start, t_end]` alongside application logs, structured telemetry events, and read-only SQLite row deltas.

2. **Layer 1 — `gemini-decision-2` Fast Typed Router & Batch Video QA**
   - **Billing**: Free-first (`10K RPD`) → Paid fallback (`140K RPD`, `$0.10 / 1M` input tokens, `$0` output tokens).
   - **Mode A (Single-Frame Warm Router, `~812 ms`)**: Evaluates 10–20 strongly typed questions (`noul` boolean, `choice` enum, `score` float) in one call, eliminating brittle regex/JSON extraction.
   - **Mode B (Batch Video QA, `~2,510 ms`)**: Feeds `[clip_NNN.mp4 + telemetry summary + DB diff]` as a single prefill and evaluates `15–100+` QA assertions concurrently (transient error toasts, loading freezes, visual corruption, UI/DB desynchronization).
   - **Implementation note**: String questions passed to `extra_questions` should always be normalized into typed `NoulQuestionParam` objects to prevent schema validation errors.

3. **Layer 2 — `gemini-4-live` Persistent Proactive Observer**
   - **Billing**: Free-first (**UNLIMITED RPD**) → Paid fallback.
   - Maintains **1 persistent WebSocket** per session (avoiding the `~2.3s` handshake overhead and context loss of 1-shot connections).
   - Streams video frames continuously with `Proactive Video` enabled and dispatches `NON_BLOCKING` tool calls to the Arbitrator.

4. **Layer 3 — `gemini-embedding-2` Multimodal Video Memory & Stuck Detection**
   - **Billing**: Free-first (`1K RPD`) → Paid fallback.
   - Embeds native video clips (`<=120s`) directly into `768-D` Matryoshka Representation Learning (MRL) vectors stored as `float32` BLOBs in a single-file SQLite database (`vector_memory.db`, zero external vector DB required).
   - **Stuck-Loop Detection**: Computes cosine similarity between consecutive clips `clip_NNN` and `clip_{NNN-1}`. When `cosine >= 0.96`, raises a `StuckLoop` signal to the Arbitrator to break out of loops or transition to `MODE_REPAIR`.
   - **Short-clip guard**: Clips smaller than `1024 B` or containing 0 frames automatically degrade to text embedding inside a `try/except` guard so an empty segment never aborts a session.

5. **Layer 4 — Multi-Tier L4 Grounding Ladder (Breaking the 20 RPD Ceiling)**
   - Instead of relying solely on a single 20 RPD endpoint, Layer 4 escalates through a quota-aware **Multi-Tier Grounding Ladder**:
     - **Tier 4b — `SoMGridGrounder` (High-Quota Free)**: Grounding via Set-of-Marks (SoM) labeled box choice and 2-pass `4×4` grid zoom backed by `gemini-decision-2` (**10K RPD** free) and `gemini-4-live` (**UNLIMITED RPD** free).
     - **Tier 5a — `CapabilityRouter` Multi-Model Free Pool**: Cascades across `gemini-robotics-er-2-preview` (**20 RPD** free) → `gemini-4-hydrogen` (**20 RPD** free) → OpenAI-compatible VLMs before paid fallback.
     - **Tier 6 — Local VLM**: Built-in OpenAI-compatible local grounding (`Deixis` / `UI-TARS` / `Qwen2.5-VL` via `llama-server`).
     - **Opt-In Low-Frequency Fallback**: `CliAgentProvider` (`tier="fallback"`) for rare hard escalations.
   - Outputs normalized `[y, x]` coordinates in `0..1000` space, converted by the grounding adapter to client-window `(x, y)` pixels.
   - **Discipline**: Never invoke Layer 4 for hotkeys, fixed menus, or deterministic scripts. Reserve it exclusively for novel, dynamic, or uncalibrated UI targets.

6. **Layer 5 — Deterministic Actuation Fabric & Safety Guards**
   - Implements the composable Layer-5 Actuation Fabric ([RFC-001](RFC-001-ACTUATION-FABRIC.md), shipped in `v0.1.0`):
     - **6-Space Geometry Engine** (`patchwork_use.core.coords` — `core/coords.py`): Typed transforms across `VirtualDesktopPx` (negative multi-monitor safe), `MonitorLocalPx` (DPI-aware), `WindowClientPx`, `ContentViewportPx` (letterbox-stripped), `Normalized1000`, and `RelativeAnchor`, plus `localized_roi_mad`.
     - **7-Tier Coordinate Resolver & Skill Distiller** (`core/grounding.py`, `core/distiller.py`): `AutoCoordinateResolver` (`anchor_cache → uia → template → ocr → som → robotics_er2 (+ coarse-to-fine ROI zoom) → deixis / direct`) backed by `LearnedAnchorCache` (64-bit dHash + pure-NumPy FFT NCC `<5 ms` local replay and drift invalidation).
     - **Modern Win32 `SendInput` HAL** (`adapters/input_win32.py`): `Win32SendInputDriver` with `MOUSEEVENTF_VIRTUALDESK`, hardware scancodes, UTF-16 `KEYEVENTF_UNICODE`, exception-safe `key_chord`, cubic Bezier drags, UIPI compatibility checks, and Tier S3 `PostMessageW`/`SendMessageW`.
     - **Bidirectional `MaaFramework` Bridge** (`adapters/maa_bridge.py`): `MaaFrameworkAdapter` (`Patchwork → MaaFramework`), `PatchworkGroundingRecognition` / `PatchworkDecisionRecognition` / `PatchworkLiveEscapeAction` (`MaaFramework → Patchwork`), and `PipelineSchemaConverter`.
     - **Zero-Dep `MacroGraph` Engine & Browser Adapter** (`macros/`, `adapters/playwright_adapter.py`): Declarative `MacroGraph` / `MacroRunner` / `MacroSkillAdapter` with `interrupt` popup priority and `WaitFreezeSpec` stability barriers, plus Tier S1 `PlaywrightAdapter` for semantic DOM/SoM automation.
   - Every synthetic input passes through `dry_run_input` (default `True`), `InputMutex`, and `KillSwitchMonitor`.

---

## 2. Four-State Arbitrator FSM

A single Arbitrator owns the global state machine and the `InputMutex` token so deterministic adapters and the live VLM observer can never contend for the cursor or keyboard.

```mermaid
stateDiagram-v2
    [*] --> MODE_SKILL : Start workflow
    MODE_SKILL --> MODE_LIVE : Adapter timeout / unknown modal / takeover requested
    MODE_LIVE --> MODE_SKILL : Recovery complete / delegate deterministic skill
    MODE_SKILL --> MODE_REPAIR : Fatal telemetry error / repeated failure / anomaly confirmed
    MODE_LIVE --> MODE_REPAIR : Unrecoverable state / StuckLoop / max exploration steps
    MODE_REPAIR --> MODE_SKILL : Fix verified & retest queued
    MODE_REPAIR --> MODE_LIVE : Live retest queued
    MODE_SKILL --> MODE_HUMAN : KillSwitch (Esc x2 or physical mouse move)
    MODE_LIVE --> MODE_HUMAN : KillSwitch (Esc x2 or physical mouse move)
    MODE_REPAIR --> MODE_HUMAN : KillSwitch
    MODE_HUMAN --> MODE_SKILL : Explicit operator resume
    MODE_HUMAN --> MODE_LIVE : Explicit operator resume
```

| State | Input Token Holder | `SkillAdapter` Status | `gemini-4-live` Status | Entry Conditions | Exit Conditions |
|---|---|---|---|---|---|
| **`MODE_SKILL`** | Active `SkillAdapter` | Running deterministic workflow | **Read-only spectator** (`0.5 FPS`, `thinking_level="minimal"`; input tools return `INPUT_LOCKED_BY_MODE`) | Session start or `MODE_REPAIR` retest pass | Task complete, adapter error/timeout, proactive anomaly, or KillSwitch |
| **`MODE_LIVE`** | `gemini-4-live` (proxied through Arbitrator) | **Stopped & released** (must confirm stopped before token transfer) | **Active driver** (`1.0 FPS`, `thinking_level="low"`/`"medium"`, input & skill-delegation tools enabled) | Exploratory flow with no deterministic script, or recovery from unexpected modal | Goal reached → `MODE_SKILL`, unrecoverable / max steps (default `25`) → `MODE_REPAIR`, or KillSwitch |
| **`MODE_REPAIR`** | **None (all synthetic input frozen)** | Stopped | Paused / low-cost keepalive or graceful disconnect with resumption handle | Confirmed visual anomaly, `StuckLoop`, unhandled exception in telemetry, or backend error | Fix applied, offline regression test passing, target restarted → resume retest |
| **`MODE_HUMAN`** | **Human operator (100% control)** | Immediately force-stopped | Input tools revoked and muted | `KillSwitchMonitor` detects **`Esc×2` (<600 ms)** or **physical mouse movement (>80 px)** | Only via explicit human `resume` command |

### Hard Concurrency & Safety Invariants

1. **Strict Single-Token `InputMutex`**: Before transitioning from `MODE_SKILL` to `MODE_LIVE`, the Arbitrator waits until the active `SkillAdapter` confirms `Stopped` (force-stopping after a 3-second timeout) before issuing the input token to the live driver.
2. **Temporary Skill Borrowing**: While in `MODE_LIVE`, the observer can invoke a deterministic sub-skill (e.g., a fast macro or batch sequence) via a `NON_BLOCKING` tool. The Arbitrator temporarily lends the token to the `SkillAdapter` and automatically returns control to `MODE_LIVE` when it completes.
3. **Hard Input Gate**: All input-mutating tools (`click_norm`, `key_action`, `drag_norm`, `scroll`) return `{"ok": false, "reason": "INPUT_LOCKED_BY_MODE"}` in `MODE_SKILL`, `MODE_REPAIR`, and `MODE_HUMAN`.
4. **Budget Circuit Breakers (`CostGuard`)**:
   - Tracks real-time per-tier `usage_metadata` (`input_text`, `input_image`, `input_audio`, `output_text`, `output_audio`, `thinking`).
   - Enforces **`$2.00/session`** and **`$10.00/day`** hard caps (persisted locally so restarts cannot bypass daily limits).
   - Triggers automatic `StuckLoop` escalation if 5 consecutive clicks land within a 30 px radius while frame `MAD < 2.0`.

---

## 3. `gemini-4-live` Protocol Engineering Notes

Production runs against `google-genai >= 2.3.0` uncovered five essential WebSocket protocol constraints:

1. **Include `Modality.AUDIO` + `output_audio_transcription` to Avoid `1007` Rejection**
   - `gemini-4-live` is an audio-native live model; requesting `response_modalities=["TEXT"]` alone can trigger WebSocket error `1007`.
   - Set `response_modalities=[types.Modality.AUDIO]` alongside `output_audio_transcription=types.AudioTranscriptionConfig()`.
   - Discard incoming PCM audio bytes in the driver (unless debugging) and drive all control flow through structured `tool_call` events. Instruct the model in `system_instruction` to stay completely silent on normal frames so high-cost audio output tokens stay near zero.

2. **Enable `Proactive Video`**
   - Configure `proactivity=types.ProactivityConfig(proactive_audio=True, proactive_video=True)` and `turn_coverage="TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO"`.
   - On normal frames the model emits zero output and zero interruptions; when an anomaly appears (unexpected modal, freeze, error banner, rendering glitch), it proactively emits a `tool_call`.

3. **Break Past the ~2-Minute Uncompressed Limit with `SlidingWindow` Compression**
   - Uncompressed audio/video streams hit the 128K context limit in roughly 2 minutes.
   - Enable `context_window_compression=types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow(target_tokens=32768))` to run arbitrarily long sessions while cutting per-tool-call recomputation cost by ~75%.

4. **Handle `GoAway` Seamlessly via `SessionResumptionConfig`**
   - Persist the latest session resumption handle and pass `session_resumption=types.SessionResumptionConfig(handle=saved_handle)`.
   - When the server sends a `GoAway` frame, reconnect within ~1 second using the saved handle without losing session continuity.

5. **Declare All Tools `NON_BLOCKING`**
   - Set `behavior="NON_BLOCKING"` on every `FunctionDeclaration` so video streaming never stalls while an actuator executes.
   - Track turn lifecycle via `interaction_status` (`IN_PROGRESS` / `IDLE`) rather than relying solely on `turn_complete`.

### Reference Connection Configuration

```python
import os
from google import genai
from google.genai import types

client = genai.Client(api_key=os.environ["GEMINI_API_KEY_FREE"])

config = types.LiveConnectConfig(
    response_modalities=[types.Modality.AUDIO],
    output_audio_transcription=types.AudioTranscriptionConfig(),
    thinking_config=types.ThinkingConfig(thinking_level="minimal"),
    proactivity=types.ProactivityConfig(
        proactive_audio=True,
        proactive_video=True,
    ),
    context_window_compression=types.ContextWindowCompressionConfig(
        sliding_window=types.SlidingWindow(target_tokens=32768),
    ),
    session_resumption=types.SessionResumptionConfig(handle=saved_handle),
    system_instruction=types.Content(parts=[types.Part(text=SYSTEM_PROMPT)]),
    tools=[types.Tool(function_declarations=TOOL_DECLARATIONS)],
)
```

---

## 4. MAD Frame-Diff Deduplication & Coordinate Grid

To minimize bandwidth and video input tokens (`~258 tokens/frame` at `768x768` JPEG quality 75):

- **Adaptive Frame Rate**:
  - `MODE_SKILL` (spectator): **`0.5 FPS`** (1 frame every 2 seconds).
  - `MODE_LIVE` (active driver): **`1.0 FPS`**.
- **MAD Frame-Diff Deduplication**:
  - Before uploading a frame, compute the Mean Absolute Difference (MAD) between a downscaled thumbnail of the current frame and the last transmitted frame.
  - If `MAD < 1.5` and the heartbeat interval (`10s`) has not elapsed, **skip upload**. Static freezes are caught by the local watchdog timer combined with the 10-second heartbeat frame.
  - This cuts video input tokens by **40%–60%** during idle screens, loading bars, and dialogs.
- **Optional `10×10` Normalized Grid Overlay (`MODE_LIVE` only)**:
  - Overlay a subtle `0.0..1.0` crosshair grid (step `0.1`, 1 px, alpha `0.25`) only when in `MODE_LIVE` to improve coarse pointing accuracy to `<15 px` at 1080p.
  - Never draw the grid in `MODE_SKILL` spectator mode so it never interferes with visual anomaly detection.

---

## 5. Four-Signal Evidence Schema (`patchwork.incident_bundle/v2`)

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

## 6. `v0.1.2` / `v0.1.3` Hourglass Runtime Architecture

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
