---
name: patchwork-use-computer-qa
description: Autonomous computer-use execution, multimodal video QA, and four-signal root-cause debugging using Patchwork-Use (ffmpeg 720p@5fps + gemini-decision-2 + gemini-4-live + gemini-embedding-2 + gemini-robotics-er-2-preview + deterministic SkillAdapters). Use when automating desktop/web/mobile apps, investigating UI or backend bugs, or running regression suites safely.
---

# Patchwork-Use — Computer-Use & Multimodal QA Skill

This skill defines the standard operating procedure (SOP) for AI agents using **Patchwork-Use** to automate applications, verify visual and backend behavior, triage incidents, and leave the host environment clean.

---

## 0. Fast Bail-Out Gate (10-Second Scope Check)

Name the missing capability first. If existing tools cover the task, use them unless the user explicitly requires an integration. Load only missing components. Check `patchwork-use doctor --json` only if needed.

Before reading repository docs, probing API keys, or importing any `Patchwork-Use` module, check four conditions:
1. Is the input strictly **offline & static** (local MP4/images/files, no live GUI or interactive app state loop)?
2. Is the task **one-off** (will not be replayed repeatedly at batch scale)?
3. Are there **zero external side effects, cross-process resource leases, or crash-resume requirements**?
4. Does your host agent already possess sufficient **native vision, code, and domain reasoning** (e.g., native multimodal vision + `OpenCV`/`FFmpeg`/Python)?

> **Rule**: If all four are **YES**, **bail out immediately at Step 0** and solve the task directly with native tools. Do **not** spend turns troubleshooting proxies/keys or force-fitting a single local helper (such as `mad_frame_diff`) just to satisfy nominal framework usage — the recorded runs showed extra work and one strategy change (see [CASE-STUDY-NEGATIVE-CONTROL.md](CASE-STUDY-NEGATIVE-CONTROL.md)).

---

## 1. Core Operating Principles

1. **Free-First Routing & Hard Cost Caps**
   - Always load keys from `.env.local` (gitignored) or environment variables (`GEMINI_API_KEY_FREE` first; optional `GEMINI_API_KEY_PAID` fallback). **Never print or log raw API keys.**
   - All 4 cloud layers (`gemini-decision-2`, `gemini-4-live`, `gemini-embedding-2`, `gemini-robotics-er-2-preview`) must route Free-first → Paid fallback on `429`/quota exhaustion and log `tier_used` + `fallback_reason`.
   - Keep `CostGuard` active (`$2.00/session`, `$10.00/day` default caps).

2. **Deterministic-First / Capability-Tier Discipline (`P0 → P6`) & Multi-Tier L4 Grounding Ladder**
   - `gemini-robotics-er-2-preview` Free tier is strictly limited (**20 RPD**). To conserve it and break the 20 RPD ceiling, Layer 4 routes through the **Multi-Tier L4 Grounding Ladder**: Tier 4b `SoMGridGrounder` (`gemini-decision-2` 10K RPD / `gemini-4-live` UNLIMITED RPD via SoM box choice & 2-pass `4×4` grid zoom) → Tier 5a `CapabilityRouter` multi-model free pool (`gemini-robotics-er-2-preview` 20 RPD → `gemini-4-hydrogen` 20 RPD → OpenAI-compat VLMs) → Tier 6 local `Deixis` → opt-in low-frequency `CliAgentProvider` (`tier="fallback"`).
   - **Never burn spatial grounding calls** on tasks solvable at lower tiers: prefer `P0 API/CLI` (`CliCapabilityAdapter`) → `P1 Browser` (`PlaywrightAdapter`) → `P2 UIA` (`DesktopUiaCapabilityAdapter`) → `P3 Verified Skill` ([`skills_catalog/`](../skills_catalog/README.md) / `SkillExecutor`) → `P4 CV/OCR` before falling back to `P5 VLM` or `P6 SendInput`.
   - Route all actions through `ActionGateway` with an active `ControlLease` and verified `WorldStateStore` window focus.

3. **Safety Defaults & Durable Execution**
   - Start new workflows with `dry_run_input=True` and run `patchwork-use dry-run` / `patchwork-use selftest` before enabling live OS input.
   - Always keep `ActionGateway`, `InputMutex`, `InterruptionController` (`stop_speaking`/`stop_thinking`/`stop_acting`), and `KillSwitchMonitor` (`Esc×2` / physical mouse movement) enabled during live runs.
   - For multi-step unattended jobs, use `TaskEngine` + SQLite WAL `EventStore` with `external_write` reconcilers so crash-resume never silently double-executes side effects.
   - Open target SQLite databases strictly read-only (`?mode=ro` via `ReadOnlySqliteObserver`).
   - External coding agents should connect via the **11-tool stdio MCP server** (`patchwork-use mcp`, exposing `computer_observe` .. `policy_inspect`) or JSON CLI (`patchwork-use task|skill|incident ...`) rather than invoking raw input drivers directly.

---

## 2. Standard QA & Debugging Workflow

### Step 0 — Pre-Flight Checks
1. Verify offline readiness:
   ```bash
   patchwork-use dry-run
   patchwork-use selftest
   ```
2. Verify Free-tier API connectivity before launching long sessions:
   ```bash
   patchwork-use check-api --tier free
   ```
3. Confirm the target window/app is running and capture coordinates are DPI-aware (`PerMonitorV2` on Windows). Never cache stale window handles (`HWND`) across app restarts.

### Step 1 — Run Hybrid Observation + Actuation Loop
- Start **Layer 0** rolling capture (`1280x720@5fps` MP4 clips + `TimeSlicePacket`).
- Keep **Layer 2** (`gemini-4-live`) on **1 persistent WebSocket** with `Proactive Video`, `SlidingWindow` compression (`32,768` tokens), `SessionResumptionConfig`, and `NON_BLOCKING` tools. Never revert to 1-shot cold WebSockets.
- Use **Layer 1A** (`gemini-decision-2`, Mode A) for fast typed state checks (`~812 ms`) and **Layer 1B** (Mode B) for 1-prefill batch video QA (`15–100+` assertions per clip).
- Feed every completed clip to **Layer 3** (`gemini-embedding-2`) for `768-D` MRL indexing in `vector_memory.db` (gracefully falling back to text embedding if a clip is `<1024 B` or 0 frames).

### Step 2 — Four-Signal Root-Cause Triangulation
**Never diagnose a failure from a single screenshot or adapter exit code alone.** Whenever an assertion fails or `patchwork.incident_bundle/v2` is emitted, cross-check all four signals over `[t_start, t_end]`:

1. **Signal 1 — Video & Visual Audit**: Rolling MP4 clip, keyframe, `gemini-decision-2` batch assertions (note: static 10–15s clips can false-positive `ui_unresponsive_or_stuck`; always cross-check with telemetry).
2. **Signal 2 — Application Logs**: Incremental stdout/stderr or log-file lines within the slice.
3. **Signal 3 — Telemetry / Network / Exceptions**: Unhandled exceptions, HTTP/RPC 4xx/5xx responses, latency spikes.
4. **Signal 4 — Read-Only DB Diff**: Row deltas on target tables (filtering out noisy heartbeat/timestamp tables).

| Observed Pattern | Classification | Correct Action |
|---|---|---|
| Adapter fails (`ok=False`), zero telemetry/backend errors, zero DB delta | **Automation miss** (stale focus, unexpected modal, shifted layout) | Restore focus, dismiss modal, or update deterministic selector/coordinates. Do **not** blame the backend. |
| Adapter reports `ok=True`, but expected DB/state delta is `0` and no confirmation event occurred | **False Pass** | Treat as unverified; tighten post-condition assertions using Signal 3 & Signal 4. |
| Backend 5xx / protocol error, unhandled client exception, infinite spinner, or state rollback after reload | **Real Application / Backend Bug** | Write a failing offline regression test first → apply minimal fix → verify offline tests pass → retest live. |

### Step 3 — Stuck-Loop Recovery & Skill Distillation
- **Automatic Triggers (`MultiSignalStuckDetector` + Layer 3)**:
  - Layer 3 reports `cosine >= 0.96` between consecutive video clips.
  - `MultiSignalStuckDetector` fuses 5 signals (visual stagnation, repeated actions, failure streaks, oscillation, timeout/no-progress) to classify stuck states before token budgets burn out.
- **Recovery Protocol**:
  1. Freeze synthetic input via `InterruptionController.stop_acting()` and transition to `MODE_LIVE` (if recoverable via alternate navigation) or `MODE_REPAIR` (if blocked by a defect).
  2. Emit `patchwork.incident_bundle/v2` (and inspect via `patchwork-use incident inspect` or MCP `incident_inspect`) before attempting any code fix.
  3. **2-Attempt Cap**: Never loop infinitely on the same failing step. If 2 targeted repair-and-retest cycles fail on the same step, halt and escalate to the operator with the incident bundle.
- **Post-Success Distillation**:
  - After a novel exploratory workflow succeeds, compile the recorded trajectory into a `VerifiedSkill` (`SkillCompiler` + `OutcomeVerifier`) so future runs replay at `$0` with single-step drift self-healing and optional MaaFramework `.maa.json` export.

---

## 3. Mandatory Teardown & Cleanup Checklist

Before finishing a session (or after an abort/KillSwitch), verify all 5 items:

1. **Zero Lingering Child Processes**: Confirm `ffmpeg`, local VLM servers (`llama-server`), and external adapter daemons started by the session are cleanly terminated.
2. **Input Safety Restored**: Confirm `InputMutex` is released and `dry_run_input=True` remains the default in config files.
3. **No Leaked Secrets or Temp Artifacts**: Confirm `.env.local` is untracked and temporary frames/clips live only in the designated output/temp directory.
4. **GPU / Memory Returned to Baseline**: Confirm encoder sessions and any optional local VLM processes have released VRAM/RAM.
5. **Target State Integrity**: Confirm read-only telemetry observers did not mutate target databases or application binaries.
