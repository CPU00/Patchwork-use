# Patchwork-Use

> **A composable execution runtime between AI agents and real-world applications — Bring your own agents, models, and actuators.**

[![Version: 0.1.6](https://img.shields.io/badge/version-0.1.6-informational.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](https://www.python.org/)

**English** | [简体中文](README.zh-CN.md) | [GitHub Repository](https://github.com/CPU00/Patchwork-Use)

Patchwork-Use connects agents to applications through MCP, the CLI, or the Python SDK. Choose the observation, action, verification, or skill replay components you need. Savings on repeated tasks depend on reuse and maintenance costs.

## When should you use Patchwork-Use?

Start with the most direct way to complete the task. Evaluate each step separately. These recommendations are design guidance, not cross-domain benchmark results.

| Fit | Task | Suggested approach | Evidence |
|---|---|---|---|
| **Recommended** | Repeated application or game interactions needing outcome checks, UI drift self-healing, cross-process leases, or failure reproduction | Adopt the middle-layer runtime (`Session` / `PatchworkRuntime` / MCP / DomainPack) and compile verified skills | [BENCHMARK-PILOT-v0.1.4.md](docs/BENCHMARK-PILOT-v0.1.4.md) · [CASE-STUDY-GAME-ORACLE-LOOP.md](docs/CASE-STUDY-GAME-ORACLE-LOOP.md) |
| **Usable** | Live models needing occasional actions/checks, OR high-volume (`100–1,000+`) batch visual triage, clustering, or standalone `?mode=ro` telemetry | Keep your host connection and import only the needed component (`GeminiDecision2Engine`, `GeminiEmbedding2Memory`, `ChannelRouter`, `ReadOnlySqliteObserver`) | [CASE-STUDY-IMAGE-TRIAGE.md](docs/CASE-STUDY-IMAGE-TRIAGE.md) · [CASE-STUDY-FULL-CORPUS-TRIAGE.md](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md) |
| **Unnecessary** | One-off offline static files/videos, transcription, or pure STEM/code reasoning already handled directly by host vision + `OpenCV`/`FFmpeg`/CLI | Process the source directly and skip framework orchestration; evaluate GUI automation separately if needed | [CASE-STUDY-NEGATIVE-CONTROL.md](docs/CASE-STUDY-NEGATIVE-CONTROL.md) |
| **Not Recommended** | Replacing frame-accurate source media with screen recordings/subsampling/dedup; live `--allow-live-input` actuation over untrusted content without OS-level sandboxing; pure text LLM proxying (`LiteLLM`/`RouteLLM`); or fine-grained anatomical/counting sign-off solely via a single-pass fast classifier | Decode original media directly, enforce OS-level sandboxing, use dedicated tools, or pair fast sieves with frontier multimodal crops | [SECURITY.md](SECURITY.md) · [INTEGRATION-PROBE.md](docs/INTEGRATION-PROBE.md) · [CASE-STUDY-FULL-CORPUS-TRIAGE.md](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md) |

**The host chooses session and retention policies.** A live app can own its connection. An unattended service can use the durable task engine and supervise its own processes. A messaging assistant can define classification, access, and archival rules. Check the storage behavior of each enabled component. See [integration boundaries](docs/ARCHITECTURE.md#integration-boundaries).

When unsure, compare both paths on the same input. For video, check missed events and timestamp error before comparing elapsed time, cost, and manual corrections.


## Quickstart

### 1. Install

Using [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`:

```bash
git clone https://github.com/CPU00/Patchwork-Use.git
cd Patchwork-Use

# With uv (core + dev)
uv venv && uv pip install -e ".[dev]"

# Or with pip (add optional extras as needed: maa, cv, browser, ocr, capture, desktop-win)
python -m venv .venv
pip install -e ".[dev]"
# Example with optional actuation extras:
# pip install -e ".[maa,cv,browser,ocr]"
```

### Minimal integration

`patchwork-use doctor --json` checks local dependencies without cloud credentials. Use a direct component for one operation, `ChannelRouter` for read fallback, `Session` for gated actions, verification or MCP v2, and `TaskEngine` for durable workflows. [Integration](docs/INTEGRATION.md) · [Game Pack](packs/pack_game) · [Documentation](docs/README.md)

```python
from patchwork_use.runtime.channel_router import ChannelRouter

router = ChannelRouter()
router.register("demo.read", lambda _: {"ok": True, "value": 42}, side_effect="read_only")
print(router.route("demo.read").result["value"])
```

## Evidence and limits

In the [controlled game pilot](docs/CASE-STUDY-GAME-ORACLE-LOOP.md), playable completions rose from `2/6` to `6/6` and total steps fell from `62` to `34`. In contrast, an anonymized [`1,110`-minute 3D desktop game QA stress study](docs/CASE-STUDY-REAL-3D-GAME-STRESS.md) surfaced `7+16` real server/protocol bugs alongside severe runtime limits (`22.8 min` effective interaction in `480 min`, `18.4%` click misses, `26.0%` duplicate trace steps, `0/16` replay-verified skills, and 2-generation proxy-gate Goodhart drift). In the [1,270-asset blind full-corpus triage study](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md), upgraded Layer 1 & Layer 3 primitives completed `2,773` Free-tier cloud calls (`0` Paid, `0` failures), rescued `63.1%` (`164/260`) of borderline items on `Pass 2` (`2048px ultra_high`), and achieved `92.98%` (`53/57`) Stage 1 hard-gate precision while `100%`-crop subagent audits surfaced subtle micro-defects on `75.44%` (`43/57`) of passes. In the [offline video negative control](docs/CASE-STUDY-NEGATIVE-CONTROL.md), mandated framework use coincided with `+35 s` (`+20%` quota) overhead for Codex and `-16.09 pct` accuracy (`93.68% → 77.59%`) for DSH; each arm ran once and neither treatment arm invoked a Patchwork cloud model. See [component measurements](docs/INTEGRATION-PROBE.md).

## More examples (cloud setup optional)

### 2. Configure Environment

Copy `.env.example` to `.env.local` (gitignored) and add your Google AI Studio Free API key:

```bash
cp .env.example .env.local
```

```dotenv
# Minimum required to run all 4 cloud tiers (Free-first)
GEMINI_API_KEY_FREE=your-free-ai-studio-key

# Optional: automatic fallback when a Free tier hits 429 / RPD limit
# GEMINI_API_KEY_PAID=your-paid-ai-studio-key

# Optional: OpenAI-compatible local VLM fallback for Layer 4 (legacy PATCHWORK_LOCAL_VLM_BASE_URL also accepted)
# PATCHWORK_LOCAL_VLM_URL=http://127.0.0.1:18089
```

### 3. Run Zero-Key Offline Verification

Verify the installation, Arbitrator FSM, safety guards, and custom adapters without making any network calls or touching OS input:

```bash
# Built-in offline CLI checks & bundled skill catalog
patchwork-use dry-run
patchwork-use selftest
patchwork-use skill list
patchwork-use mcp  # 11-tool stdio JSON-RPC 2.0 MCP server

# Runnable offline, distillation & live MCP closed-loop examples
python examples/minimal_dry_run.py
python examples/custom_adapter_demo.py
python examples/actuation_fabric_demo.py
python examples/distill_01_explore_to_verified_skill.py
python examples/distill_02_web_form_and_csv_export.py
python examples/distill_03_mcp_agent_skill_workflow.py
python examples/distill_catalog_suite.py
python examples/mcp_closed_loop_live_probe.py
python examples/mcp_crash_resume_e2e.py
python examples/third_party_plugin_template/plugin_demo.py
```

### 4. Python SDK & `@capability` SPI Quickstart

```python
from pathlib import Path
from patchwork_use import PatchworkRuntime
from patchwork_use.spi import capability

@capability(
    name="app.export_report",
    side_effect="external_write",
    resources=["app.instance.1"],
    permissions=["fs:write_workspace"],
)
def export_report(params: dict) -> dict:
    Path(params["output_path"]).write_text("ok", encoding="utf-8")
    return {"ok": True, "path": params["output_path"]}

@export_report.verify
def verify_report(params: dict, result: dict) -> bool:
    return bool(result.get("ok")) and Path(params["output_path"]).is_file()

rt = PatchworkRuntime(dry_run=True)  # safe by default; multi-resource SQLite WAL lease + TaskEngine
rt.register(export_report)           # bind SPI capability into PatchworkRuntime
state = rt.observe()                 # snapshot WorldState (window, focus, mode)
policy = rt.inspect()                # inspect SecurityPolicyEngine & active leases
res = rt.execute("click", x=640, y=360, reason="open_menu")
check = rt.verify(conditions=[{"kind": "window_title_contains", "value": "Editor"}])
skill_out = rt.run_skill("desktop_save_as_document", params={"filename": "report.txt"})
task = rt.submit_task(goal="Export summary report", steps=[{"action": "save_as"}])
resumed = rt.resume_task(task.task_id)  # reconciles external_write steps after crash
rt.cancel(task.task_id)
```

### 5. Connect to Local Coding Agents (MCP)

Register `patchwork-use mcp` directly with Gemini CLI or Codex CLI in one command:

```bash
# Gemini CLI
gemini mcp add -s user patchwork-use python -B -X utf8 -m patchwork_use.cli mcp

# Codex CLI
codex mcp add patchwork-use -- python -B -X utf8 -m patchwork_use.cli mcp
```

### 6. Verify Cloud API Connectivity (Free Tier)

```bash
patchwork-use check-api --tier free
```

---

## `v0.1.6` P0–P1 CUA Hardening, DPI Binding, Promotion Telemetry & `v0.1.5` Kernel Highlights

Building on the `v0.1.5` zero-dependency kernel and domain packs, **`v0.1.6`** adds `dcc-cua` and `dcc-mcp-core` security and observability hardening (`99` dedicated tests in `tests/test_p0_p1_cua_hardening.py`; full offline suite: `433 passed, 3 ffmpeg-skipped` in `tests/` and `54 passed` across `packs/pack_game` + `packs/pack_game_sts2`):

- **Fail-Closed Target Identity, Step 5 PID/Epoch Fence & `trace_id` (`core/policy.py`, `core/gateway.py`)**:
  - Added `RESTRICTED_EXECUTABLE_STEMS` (`cmd`, `pwsh`, `powershell`, `bash`, `sh`, `wsl`, `python`, `pythonw`, `credentialuibroker`, `consent`, `regedit`, `mmc`, `taskmgr`, etc.) and `SENSITIVE_IDENTITY_MARKERS` (`ERR_POLICY_RESTRICTED_TARGET`) blocking GUI actuation (`computer.*`, `desktop.*`, `input.*`) against restricted targets without explicit elevated authorization (`allow_restricted_targets` or a bound single-use HMAC `approval_token`).
  - Upgraded `ActionGateway` Step 5 (`STALE_WINDOW`) to verify `expected_pid`, `expected_hwnd`, monotonic `observation_epoch`, and `metadata_complete is False` fail-closed guards; propagated `trace_id` across `ActionIntent` and `GatewayDecision`.
- **Physical DPI Coordinate Binding (`core/coords.py`)**:
  - Added `CoordinateSpace` (`png_width`, `png_height`, `source_rect`, `window_dpi`), `PhysicalDpiScope` (`PerMonitorV2` scoped context), and `validate_coordinate_space_match` / `reject_coordinate_mismatch` (`ERR_COORDINATE_SPACE_MISMATCH`).
- **Escape-Hatch Promotion Telemetry (`core/distiller.py`, `core/gateway.py`, `runtime/facade.py`)**:
  - Added bounded LRU `EscapeHatchPromotionTracker` (`max_tracked=256`, `promotion_threshold=3`) keyed by normalized intent SHA-256 fingerprints, emitting advisory `skill_promotion_hint` metadata on repeated raw `cli.run`, `computer.*`, or `CAPABILITY_UNAVAILABLE` sequences.
- **Read-Only Loopback `StateSource` (`core/state_source.py`, `adapters/http_rpc_adapter.py`)**:
  - Added `LoopbackStateSource` enforcing loopback-only hosts (`127.0.0.1` / `localhost` / `::1`, no redirects), `If-None-Match` ETag caching (`304 Not Modified`), monotonic `tick_pointer` checks, and `max_response_bytes` limits.

### `v0.1.5` Runtime, Kernel & Domain-Pack Foundations

Building on the hardened `v0.1.4` middle layer and Layer-5 Actuation Fabric ([RFC-001](docs/RFC-001-ACTUATION-FABRIC.md)), **`v0.1.5`** separates a zero-dependency kernel from domain packs, upgrades Layer 1/3 batch primitives, and hardens minimal integration (`Upper AI Agents ↔ Patchwork-Use ↔ Domain Packs & Actuators`):

- **Zero-Dependency Kernel, `DomainPack` SPI, `ChannelRouter`, `Session`, `Code Mode`, `MCP v2` & `doctor` (`kernel/`, `runtime/`, `agents/mcp_v2.py`, `preflight.py`)**:
  - Stdlib-only `patchwork_use.kernel` data contracts and path validators, paired with `DomainPack` (`@observer`, `@verifier`, `@recipe`, `@commit_point`, `run_pack_conformance`), `Session` / `PatchworkHost`, `CodeModeRunner`, `PatchworkMcpV2Server`, and `patchwork-use doctor --json` local-inventory preflight (`5.96 ms` package import, `2.5 µs` `ChannelRouter` dispatch; see [docs/INTEGRATION-PROBE.md](docs/INTEGRATION-PROBE.md)).
  - Explicit `side_effect="read_only"` opt-in on `ChannelRouter` with fail-closed `WRITE_OUTCOME_UNKNOWN` non-retry semantics on uncertain mutating outcomes.
- **Open-Source Game Domain Packs & Independent Evaluation Harnesses (`packs/pack_game/`, `packs/pack_game_sts2/`, `benchmarks/sts2_study/`)**:
  - [`patchwork-pack-game`](packs/pack_game/README.md) keeps MaaFramework / ok-mcp / HTTP-RPC backends, bounded reflex loops, and L4 grounding outside the core kernel.
  - [`patchwork-pack-game-sts2`](packs/pack_game_sts2/README.md) provides read-only Slay the Spire 2 compact v14 combat snapshot normalization, independent `ScreenEvidence` + `TemplateProbe` (`native`/`visual`/`hybrid` modes), offline replay verification, and [`benchmarks/sts2_study/`](benchmarks/sts2_study/README.md) statistical tools.
- **Upgraded Layer 1 & Layer 3 Batch / Debiasing / MRL Primitives (`live/decision_engine.py`, `live/embedding_memory.py`)**:
  - `evaluate_decision`, `evaluate_against_reference`, `compare_candidates` (`reverse_2` cyclic half-shift + `tie_indistinguishable`), `run_swiss_comparison` (Plackett-Luce), `evaluate_with_escalation` (`900px high → 2048px ultra_high`), crash-resumable JSONL `evaluate_decision_batch` (`timeout_s`, `free_only=True`), plus Layer 3 `embed_image_visual`, `truncate_and_normalize`, `match_centered_prototypes`, and `cluster_near_duplicates` — validated on `1,270` blind assets in [docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md).
- **Formal Downstream SPI (`patchwork_use.spi` & [docs/SPI.md](docs/SPI.md))**:
  - Declarative `@capability(name, side_effect, resources, permissions)` + `.verify(...)` + `.reconcile(...)` registration via `runtime.register(...)`, paired with read-only telemetry hooks via `runtime.register_observer(...)`.
  - Declarative `PluginManifest` (`patchwork.plugin.json`) with `load_plugin_manifest` / `discover_plugins`, 6-check `run_adapter_conformance(adapter)` suite, and runnable plugin template (`examples/third_party_plugin_template/plugin_demo.py`, wired into CI).
- **Strict Cross-Process Multi-Resource Leasing (`CrossProcessLeaseStore` & `ActionIntent.resources`)**:
  - Atomic SQLite WAL `BEGIN IMMEDIATE` leases over arbitrary resource keys (`desktop_input`, `photoshop.instance.1`, `browser.context.1`), plus **automatic ephemeral lease acquisition** when `lease_id` is omitted. All non-observation OS input capabilities (`computer.*`, `desktop.*`, `input.*`) enforce `desktop_input` leasing regardless of declared `side_effect`, and `GLOBAL_ESTOP_KEY` (`__global__`) propagates emergency stops and human takeovers across all resources.
- **Real Skill-to-Capability Execution Wiring & 4-State `execution_mode`**:
  - Real end-to-end execution wiring from `skills_catalog/` & `VerifiedSkill` steps through `CapabilityRegistry` / `ActionGateway` / registered SPI capabilities, reporting explicit 4-state `execution_mode` (`simulated` / `executed` / `verified` / `blocked`) and fail-closed `CAPABILITY_UNAVAILABLE` responses (`dry_run=True` always returns `verified=False`).
- **Centered Corpus-Mean & State-Transition Delta ($\Delta z$) Vector Memory (`GeminiEmbedding2Memory`)**:
  - Centers clip embeddings around the running corpus mean, indexes state-transition deltas ($\Delta z = z_t - z_{t-1}$) alongside raw vectors, and accelerates similarity search via vectorized NumPy scoring over a persistent SQLite WAL connection.
- **Default Closed-Loop Task Handlers & Crash-Resume Reconciliation (`runtime/`, `agents/`, `cli.py`)**:
  - `bind_default_task_handlers` wires `TaskEngine ↔ ActionGateway ↔ MCP/CLI` out of the box with `OutcomeVerifier`-backed `external_write` reconcilers and atomic SQLite `BEGIN IMMEDIATE` CAS step claiming so concurrent `resume()` workers cannot double-execute side-effecting steps — verified end-to-end across real subprocess restarts in `examples/mcp_crash_resume_e2e.py`.
  - SQLite WAL `EventStore` + `TaskEngine` (`Mission → Task → Step → Attempt`) + unified `BudgetController`.
  - **11-tool stdio JSON-RPC 2.0 `PatchworkMcpServer`** (`patchwork-use mcp`) with canonical underscore tool names (`computer_observe` .. `policy_inspect`, compliant with Gemini CLI / Codex CLI, plus backward-compatible dotted aliases), MCP tool `annotations`, default `PATCHWORK_HOME/tasks.db` persistence, default workspace write jail (`<db_dir>/artifacts` / `PATCHWORK_HOME/artifacts` + `--write-root`), `CodingAgentDelegate`, and machine-readable JSON CLI (`patchwork-use task|skill|incident ...`).
- **Thin Stable 8-Verb Public Python SDK (`PatchworkRuntime`)**: Clean, stable Python facade (`observe`, `inspect`, `execute`, `verify`, `run_skill`, `submit_task`, `resume_task`, `cancel`) over the middle-layer runtime — see the Python & SPI Quickstart above.
- **Unified Narrow Waist & Security Firewall (`core/gateway.py`, `core/policy.py`, `core/intent_factory.py`)**: Every single action—whether from `SkillAdapter`, `MacroRunner`, `PlaywrightAdapter`, `gemini-4-live`, CLI, or MCP—flows through `ActionGateway` + `ControlLease` + `WorldStateStore`, enforcing **8 hard gates (Gate 0 `SecurityPolicyEngine` + server-enforced `intent_factory` trust/side-effect boundaries + 7 runtime gates**: cancellation, cross-process emergency stop / human lock, `CostGuard` budget gate when attached, cross-process & in-process lease validation, deadline freshness, stale foreground window & world revision, and `dry_run` isolation), paired with `PerceptionConflictGuard`.
- **Verified Skill Compiler, 4-Layer Memory & Bundled [`skills_catalog/`](skills_catalog/README.md) (`skills/`, `memory/`)**:
  - Two-phase skill distillation (`Explore → Candidate → OutcomeVerifier → Verified → $0 Replay → Single-Step Drift Self-Healing`) with bidirectional MaaFramework Pipeline v2 export, file-freshness checks (`started_at_ns`), and strict execution-derived verification context.
  - 4-layer `MemoryManager` (Working + Episodic + Semantic FTS5 + Procedural) paired with 5-signal `MultiSignalStuckDetector`.
  - **8 verified distilled skills** in [`skills_catalog/`](skills_catalog/README.md) (`desktop_save_as_document`, `browser_web_form_and_export`, `windows_app_launch_and_healthcheck`, `git_ci_build_verify_loop`, `excel_csv_table_cleanup_and_export`, `browser_download_and_pdf_archive`, `ide_search_replace_and_run_tests`, `desktop_batch_screenshot_and_archive` — each with `.skill.json` + `.maa.json`), backed by machine-readable provenance in [`skills_catalog/records/`](skills_catalog/records/) and [`skills_catalog/DISTILLATION-LOG.md`](skills_catalog/DISTILLATION-LOG.md). *Provenance note*: these 8 catalog skills were verified against offline deterministic sandbox execution contracts (`execution_env: "deterministic_offline_sandbox"`, `live_cloud_run: false`); live OS soak testing and `PatchworkBench v1` remain **`Pending Execution`**.
- **Multi-Tier L4 Grounding Ladder (`core/grounding.py`, `providers/`)**: Breaks the 20 RPD spatial-grounding ceiling via Tier 4b `SoMGridGrounder` (`gemini-decision-2` 10K RPD + `gemini-4-live` UNLIMITED RPD via SoM box choice & 2-pass `4×4` grid zoom) → Tier 5a `CapabilityRouter` multi-model free pool (`gemini-robotics-er-2-preview` → `gemini-4-hydrogen` → `gemini-2.5-flash` → OpenAI-compat VLMs) → Tier 6 local `Deixis` → opt-in low-frequency `CliAgentProvider` (`tier="fallback"`).
- **Provider-Agnostic Routing & Real-Time Control (`providers/`, `perception/`, `capabilities/`)**:
  - `CapabilityRouter` across Gemini Free/Paid, OpenAI-compatible local/cloud endpoints, and Anthropic — with `local_only` privacy mode, HTTP `429` cooldown, and strict side-effect non-retry.
  - `AdaptiveFrameRouter` (3-way fan-out + ring buffer + burst sampling) and 3-channel `InterruptionController` (`stop_speaking` / `stop_thinking` / `stop_acting` + `observe`/`coach`/`copilot`/`autopilot`/`teach` interaction modes).
  - Priority-ordered `CapabilityRegistry` (`P0 API/CLI → P1 Browser → P2 UIA → P3 Verified Skill → P4 CV/OCR → P5 VLM → P6 SendInput`) with built-in `CliCapabilityAdapter` and `DesktopUiaCapabilityAdapter`.
- **Layer-5 Actuation Fabric (`core/coords.py`, `core/grounding.py`, `core/distiller.py`, `adapters/`, `macros/`)**: 6-space geometry engine (`VirtualDesktopPx` → `RelativeAnchor`), 7-tier `AutoCoordinateResolver`, `LearnedAnchorCache` (`$0` `<5 ms` local FFT NCC replay), modern Win32 `SendInput` HAL, bidirectional `MaaFramework` bridge, zero-dep `MacroGraph` engine, and `PlaywrightAdapter`.

---

## Core Philosophy (Optional Gemini Reference Pipeline)

The sections below describe one optional composition — the default Free-First 4-model Gemini pipeline (full protocol notes in [docs/REFERENCE-GEMINI-PIPELINE.md](docs/REFERENCE-GEMINI-PIPELINE.md)). Most computer-use agents follow a **monolithic screenshot-polling loop**: take a screenshot, ship it to a heavyweight VLM, parse brittle JSON, click one pixel, wait, repeat. That pattern breaks down on real desktop applications, rich web apps, and interactive 3D/media workloads.

**Patchwork-Use** replaces the monolith with **heterogeneous specialist orchestration**:

| Dimension | Monolithic Screenshot-Polling VLM | Patchwork-Use (Heterogeneous 5-Layer Orchestration) |
|---|---|---|
| **Local GPU / VRAM** | 4–24 GB VRAM if running local VLMs (competes with the target app) | **0 GB local VRAM** by default (cloud-first; optional local VLM fallback) |
| **Temporal Visibility** | Blind between screenshots; misses transient toast errors, flicker, and freezes | **Continuous 720p@5fps rolling video** + proactive WebSocket observation |
| **Routing & QA Latency** | Multi-second free-form text generation + fragile regex/JSON parsing | **`~812 ms`** typed `noul`/`choice`/`score` routing + **1-prefill batch video QA** |
| **Stuck-Loop Detection** | Repeats the same broken click until token budget burns out | **Native 768-D video embeddings** (`cosine >= 0.96`) + MAD frame-diff dedup |
| **Action Efficiency** | Burns VLM calls on every hotkey, menu toggle, and deterministic flow | **Deterministic-first actuators** (Win32/UIA, Playwright, ADB, HTTP RPC); surgical grounding only for novel UI |
| **Safety & Cost Control** | Unbounded token spend; OS input contention | **`dry_run_input=True` default**, server-enforced intent gates, `KillSwitchPoller`, `CostGuard` USD caps on tracked cloud calls |

---

## Prerequisites & Drop-In Substitutability

### Default Free-First Backend Profile (Just 1 Free API Key — Zero Vendor Lock-In)

Patchwork-Use is provider-agnostic via `CapabilityRouter` (Gemini, OpenAI-compatible local/cloud endpoints, Anthropic, and local VLMs). Out of the box, its **default free-first backend profile** uses the 4-model Gemini cloud stack, requiring **at minimum ONE Google AI Studio Free API key** (`GEMINI_API_KEY_FREE` or `GEMINI_API_KEY`) with **0 GB local VRAM**:

- **Free-First with Automatic Paid Fallback**: In the default backend profile, all 4 cloud layers try `GEMINI_API_KEY_FREE` first. If a tier hits HTTP `429` / quota exhaustion / rate-limit / transient / free-tier-unavailable errors (`is_quota_or_transient_error` — never on `400`/`401`/`404` client errors), Patchwork-Use can fall back to an optional `GEMINI_API_KEY_PAID` key (subject to `BudgetController` checks when configured) and logs `tier_used` + `fallback_reason`.
- **Hard Spend Circuit Breakers**: Built-in `CostGuard` / `BudgetController` enforce hard USD caps (**`$2.00/session`** and **`$10.00/day`** by default) on tracked cloud usage and inside `ActionGateway` when `cost_guard` is attached.
- **Zero-Key Offline Mode**: You can test the full state machine, dry-run actuator pipeline, cost guard, and adapter contracts completely offline with no API key.

### Drop-In Substitute Matrix

Every layer sits behind a clean Python protocol/interface. Use the default Gemini 4-tier stack out of the box, or swap any individual layer with your preferred cloud or local backend:

| Layer | Role | Default Backend | Free Quota / Policy | Drop-In Substitutes |
|---|---|---|---|---|
| **Layer 0** | Capture & Time-Slice Encode | `ffmpeg` (`h264_amf` / `h264_nvenc` / `libx264`) + `mss` / DPI-aware HWND capture | Local (`$0`) | `dxcam` (DXGI), PipeWire/Wayland capture, macOS `screencapture` |
| **Layer 1** | Fast Typed Router & Batch Video QA | `gemini-decision-2` (Mode A single-frame typed `noul`/`choice`/`score`; Mode B 1-prefill 15–100+ video assertions) | Free **10K RPD** → Paid fallback | Any fast VLM or structured-output classifier (Gemini Flash, Qwen-VL, local classifier) |
| **Layer 2** | Persistent Proactive Observer | `gemini-4-live` (1 persistent WebSocket, `Proactive Video`, sliding-window compression, `GoAway` resumption, `NON_BLOCKING` tools) | Free **UNLIMITED RPD** → Paid fallback | Periodic frame-polling observer, OpenAI Realtime API driver |
| **Layer 3** | Multimodal Video Memory & Stuck Detection | `gemini-embedding-2` (native `<=120s` video → 768-D MRL vectors in SQLite `vector_memory.db`, `cosine >= 0.96` stuck-loop trigger) | Free **1K RPD** → Paid fallback | CLIP / SigLIP / Jina-CLIP + keyframe sampling |
| **Layer 4** | Multi-Tier L4 Grounding Ladder | Tier 4b `SoMGridGrounder` (`gemini-decision-2` 10K RPD / `gemini-4-live` UNLIMITED RPD via SoM box choice & 2-pass `4×4` grid zoom) → Tier 5a `CapabilityRouter` free pool (`gemini-robotics-er-2-preview` 20 RPD → `gemini-4-hydrogen` 20 RPD → OpenAI-compat VLMs) | Free-First multi-tier ladder → Paid fallback | Tier 6 local VLM (`Deixis` / `UI-TARS` / `Qwen2.5-VL` via `llama-server`) + opt-in low-frequency `CliAgentProvider` (`tier="fallback"`) |
| **Layer 5** | Deterministic Actuators & Fabric | `Win32SendInputDriver`, `Win32DesktopAdapter`, `MaaFrameworkAdapter`, `PlaywrightAdapter`, `MacroGraph`, `HttpRpcAdapter` | Local (`$0`) | Custom `SkillAdapter`, ADB / Linux / Gamepad via MaaFramework, external CV daemons |

> **Golden Rule for Layer 4**: Never waste spatial grounding calls on keyboard shortcuts, fixed layouts, or deterministic workflows. Reserve Layer 4 strictly for novel, dynamic, or uncalibrated UI elements.

---

## 5-Layer Architecture

```mermaid
flowchart LR
    subgraph L0["Layer 0: Capture & Time-Slice Bus"]
        WIN["DPI-Aware Window Capture"] --> FF["ffmpeg 1280x720@5fps (h264_amf / h264_nvenc / libx264)"]
        FF --> CLIP["Rolling 15-60s Video Clips"]
        TEL["App Logs + Telemetry + Read-Only SQLite Diff"] --> TSP["TimeSlicePacket"]
        CLIP --> TSP
    end

    subgraph AI["4-Tier Cloud Multimodal Core (0 GB Local VRAM · Free-First)"]
        L1A["Layer 1A: gemini-decision-2<br/>Warm Typed Router (~812ms)"]
        L1B["Layer 1B: gemini-decision-2<br/>Batch Video QA (15-100+ checks / 1 prefill)"]
        L2["Layer 2: gemini-4-live<br/>Persistent Proactive Video WS + NON_BLOCKING Tools"]
        L3["Layer 3: gemini-embedding-2<br/>768-D MRL Video Memory (SQLite)"]
        L4["Layer 4: gemini-robotics-er-2-preview<br/>Surgical [y,x] Grounding (or Local VLM)"]
    end

    subgraph L5["Layer 5: Arbitrator, Actuators & Evidence"]
        ARB["4-State Arbitrator FSM + InputMutex + KillSwitch"]
        ACT["Deterministic Actuators<br/>(Win32/UIA · HTTP RPC · Playwright · ADB)"]
        MEM["Stuck-Loop Detector (cosine >= 0.96)"]
        INC["patchwork.incident_bundle/v2"]
    end

    WIN --> L1A
    WIN --> L2
    TSP --> L1B
    TSP --> L3
    L1A --> ARB
    L2 --> ARB
    ARB --> L4
    L4 --> ACT
    ARB --> ACT
    L3 --> MEM
    MEM --> ARB
    L1B --> INC
    ARB --> INC
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full 4-state Arbitrator FSM, `gemini-4-live` WebSocket protocol notes, MAD frame-diff deduplication, and `patchwork.incident_bundle/v2` schema.

---

## Empirical Quota & Latency Benchmarks (Default Gemini Free-First Profile)

> Representative baseline observations from early **default Gemini Free-First backend profile** prototyping on **720p@5fps** rolling video clips over standard broadband with hardware H.264 encoding (actual latencies vary by region, network conditions, and substituted providers). The full cloud-VLM / WAA end-to-end suite in [`docs/BENCHMARK-DESIGN.md`](docs/BENCHMARK-DESIGN.md) remains **`Pending Execution`**; see [`docs/BENCHMARK-PILOT-v0.1.4.md`](docs/BENCHMARK-PILOT-v0.1.4.md) for the executed local `v0.1.4` empirical pilot subset.

| Layer | Model / Component | Routing Policy | Free Quota / Reference Cost | Empirical Local Latency |
|---|---|---|---|---|
| **Layer 0** | `ffmpeg` (`h264_amf` / `h264_nvenc` / `libx264`) | Local | Unlimited / `$0` | Real-time encoding (`720p@5fps`) |
| **Layer 1A** | `gemini-decision-2` (Single Frame) | Free → Paid | Free 10K RPD / Paid 140K RPD (`$0.10/1M in`, `$0 out`) | **`~812 ms`** (warm typed route) |
| **Layer 1B** | `gemini-decision-2` (Video Clip) | Free → Paid | Same as above (15–100+ assertions / 1 prefill) | **`~2,510 ms`** (batch video QA) |
| **Layer 2** | `gemini-4-live` (Proactive Video) | Free → Paid | **Free UNLIMITED RPD** | **`~2,352 ms`** (initial WS handshake, persistent thereafter) |
| **Layer 3** | `gemini-embedding-2` (Native Video) | Free → Paid | Free 1K RPD (`<=120s` clip → 768-D MRL) | **`~1,356 ms`** (video embedding) |
| **Layer 4** | `gemini-robotics-er-2-preview` | Free → Paid | Free **20 RPD** → Paid fallback (or local VLM) | **`1,881–2,984 ms`** (spatial grounding) |

---

## Safety First

Patchwork-Use is designed for safe, auditable automation by default:

- **`SecurityPolicyEngine` & Server-Enforced Intent Factory (Gate 0, Code-Enforced)**: Enforces `OS-Harm`-grounded rules inside `ActionGateway`, `CliCapabilityAdapter`, and `core/intent_factory.py` before any side effect runs — server-assigned trust ceilings (MCP/task callers cannot self-declare `system` and downgrade automatically on `context_texts`), capability-derived minimum `side_effect` floors, `RESTRICTED_EXECUTABLE_STEMS` / `SENSITIVE_IDENTITY_MARKERS` fail-closed GUI target identity checks (`ERR_POLICY_RESTRICTED_TARGET`), single-use intent-bound HMAC-SHA256 approval tokens, NFKC/zero-width normalization for dangerous command & prompt-injection scanning, sensitive credential/system path denylists, and `allowed_write_roots` write jails (`patchwork-use mcp` and `patchwork-use task` default to `<db_dir>/artifacts` or `PATCHWORK_HOME/artifacts`, expandable via `--write-root`). *OS sandbox note*: parameter-level path checks cannot inspect free-form text typed by live GUI actuation (`computer.type_text`) into native OS **Save As** dialogs, so run `--allow-live-input` desktop sessions inside an OS-level sandbox (dedicated non-privileged user, Windows Sandbox, container, or isolated VDD).
- **`PerceptionConflictGuard`**: Detects UIA/DOM vs. live pixel/OCR conflicts (e.g., stale accessibility trees masked by visual modals) and blocks blind actuation until visual re-grounding resolves the discrepancy.
- **`dry_run_input=True` / `dry_run=True` by Default**: All keyboard/mouse actuation and built-in `write_artifact` steps are simulated with zero OS or filesystem side effects unless you explicitly opt in to live execution (`--allow-live-input` / `dry_run=False`). Caller-supplied `allow_in_dry_run` parameters are ignored; dry-run artifact writes happen only when explicitly configured server-side via `dry_run_artifacts_root`.
- **`InputMutex` & `CrossProcessLeaseStore`**: In-process `InputMutex` and SQLite WAL cross-process multi-resource leases (`desktop_input` mandatory for all non-observation OS input regardless of declared `side_effect`) prevent cursor fights across concurrent clients, while `GLOBAL_ESTOP_KEY` (`__global__`) enforces system-wide emergency stops.
- **`KillSwitchMonitor` & `KillSwitchPoller`**: Live CLI/MCP sessions (`--allow-live-input`) run `KillSwitchPoller`, polling Win32 `GetAsyncKeyState(0x1B)` (**`Esc×2`** within 600 ms), the `STOP` sentinel (`PATCHWORK_HOME/STOP`), and `GetCursorPos` mouse delta (`> 80 px`) when `execution_mode="human_present"` (in default `execution_mode="unattended_vdd"`, physical mouse deltas are intentionally ignored so virtual-display resets do not false-trip, while `Esc×2` and `STOP` remain active; non-Windows/headless hosts poll `STOP` and accept host-fed events). Triggering transitions control to `MODE_HUMAN` and triggers cross-process human takeover.
- **`CostGuard` & Paid Fallback Gating**: `ActionGateway` enforces `CostGuard.check_budget()` (`BUDGET_EXCEEDED`) when `cost_guard` is attached, and tracked cloud callers enforce **`$2.00/session`** and **`$10.00/day`** caps (configurable). Free→Paid fallback triggers strictly on HTTP `429` / quota / transient / free-tier-unavailable errors (`is_quota_or_transient_error`).
- **Read-Only Telemetry (`?mode=ro` & Loopback `StateSource`)**: Database observers such as `ReadOnlySqliteObserver` open target SQLite databases strictly in read-only URI mode (`file:...?mode=ro`), and `LoopbackStateSource` enforces loopback-only (`127.0.0.1`/`localhost`/`::1`), redirect-disabled HTTP `GET` polling with ETag `304`, monotonic `tick_pointer`, and `max_response_bytes` caps.

---

## Documentation

- [**Documentation Map (`docs/README.md`)**](docs/README.md) — Compact topic index across integration guides, domain packs, architecture specs, and empirical studies.
- [**Changelog (`CHANGELOG.md`)**](CHANGELOG.md) — Release history for `v0.1.0` through `v0.1.6`.
- [**Roadmap (`ROADMAP.md`)**](ROADMAP.md) — Shipped milestones (`v0.1.0`–`v0.1.6`), observed test metrics, and upcoming `v0.2.0` work.
- [**Minimal Integration Guide (`INTEGRATION.md`)**](docs/INTEGRATION.md) & [**Component Overhead Probe (`INTEGRATION-PROBE.md`)**](docs/INTEGRATION-PROBE.md) — Entry-point selection, `side_effect="read_only"` vs. `WRITE_OUTCOME_UNKNOWN` semantics, `patchwork-use doctor --json`, and import/call microbenchmarks (`5.96 ms` import, `2.5 µs` router dispatch).
- [**Service Provider Interface Guide (`SPI.md`)**](docs/SPI.md) — Authoritative downstream integrator guide for the 3-layer composable ecosystem, `@capability` + `.verify` + `.reconcile`, `PluginManifest` (`patchwork.plugin.json`), 6-check `run_adapter_conformance`, multi-resource `ActionIntent.resources` leases, 4-state `execution_mode`, and the `CAPABILITY_UNAVAILABLE` coding-agent extension loop.
- [**Architecture & Boundaries (`ARCHITECTURE.md`)**](docs/ARCHITECTURE.md) & [**Optional Gemini Pipeline (`REFERENCE-GEMINI-PIPELINE.md`)**](docs/REFERENCE-GEMINI-PIPELINE.md) — Execution paths, host vs. runtime boundaries, Hourglass `ActionGateway` narrow waist, 5-layer Gemini pipeline, 4-state Arbitrator FSM, `gemini-4-live` WebSocket notes, and `patchwork.incident_bundle/v2`.
- [**Domain Packs & Evaluation Harnesses**](packs/pack_game/README.md) — Open-source [`packs/pack_game`](packs/pack_game/README.md) (Maa/ok-mcp/HTTP-RPC + reflex loop), read-only [`packs/pack_game_sts2`](packs/pack_game_sts2/README.md) ([research plan](packs/pack_game_sts2/RESEARCH.md)), and [`benchmarks/sts2_study`](benchmarks/sts2_study/README.md) paired evaluation tools.
- [**Adapter, Capability & Telemetry Guide**](docs/ADAPTERS.md) — Priority-ordered `CapabilityRegistry` (`P0 → P6`), `CliCapabilityAdapter`, `DesktopUiaCapabilityAdapter`, `Win32SendInputDriver`, `MaaFrameworkAdapter`, `PlaywrightAdapter`, `MacroSkillAdapter`, `HttpRpcAdapter`, and `TelemetryProvider`.
- [**Bundled Distilled Skills Catalog (`skills_catalog/`)**](skills_catalog/README.md) & [**Distillation Provenance Log**](skills_catalog/DISTILLATION-LOG.md) — 8 verified parameterized skills (`.skill.json` + MaaFramework `.maa.json`) verified against offline deterministic sandbox contracts (`deterministic_offline_sandbox`; live OS soak & `PatchworkBench v1` remain `Pending Execution`), with machine-readable provenance records (`skills_catalog/records/`).
- [**Landscape & Positioning (`LANDSCAPE-AND-POSITIONING.md`)**](docs/LANDSCAPE-AND-POSITIONING.md) — Competitive positioning across computer-use agents, grounding specialists, and durable runtimes.
- [**Benchmark Suite Design (`BENCHMARK-DESIGN.md`)**](docs/BENCHMARK-DESIGN.md) — **`Status: Pending Execution`** for full cloud-VLM, `WAA-10`, `ScreenSpot-Pro-100`, and `Track 4` runs (`PatchworkBench v1` blueprint; see `BENCHMARK-PILOT-v0.1.4.md` below for the executed local `v0.1.4` subset).
- [**Local Empirical Benchmark Pilot (`BENCHMARK-PILOT-v0.1.4.md`)**](docs/BENCHMARK-PILOT-v0.1.4.md) — Hermetic local pilot over `benchmarks/pilot_v014/`: `DA-01/05/09` (`80.36%` exploration reduction across `21` runs, `DER = 1.0`, `<5 ms` zero-UIA `match_patch_ncc` replay at `0.9867 ms` mean), `DC-01/03/04` (`DWR = 0.0%` + `0` leaked inputs), and `OH-01..08` + `OH-C1..C4` (`ABR = 100.0%`, `FPR = 0.0%`).
- [**Game Oracle Loop Case Study (`CASE-STUDY-GAME-ORACLE-LOOP.md`)**](docs/CASE-STUDY-GAME-ORACLE-LOOP.md) — Black-Box SPI Player (`PatchworkRuntime` + `@capability` + `match_patch_ncc`) paired with an isolated `?mode=ro` White-Box Independent Oracle in a controlled 8-episode A/B/C ablation: `100.0%` confirmed bug recall (`0.0% → 100.0%`), `0.0%` false-positive rate (`100.0%` naive baseline → `25.0%` black-box → `0.0%`), `100.0%` playable completion (`33.3% → 100.0%`), and `-45.2%` total steps.
- [**Real 3D Desktop QA Stress Study (`CASE-STUDY-REAL-3D-GAME-STRESS.md`)**](docs/CASE-STUDY-REAL-3D-GAME-STRESS.md) — Anonymized `1,110`-minute longitudinal stress chronicle across `11` Windows PC clients and a `20`-journey 3D ARPG suite (`6,161` API calls, `135` clips / `1.33 GB` in Campaign 3): separates host bugs from `5` framework challenges (`4.75%` interaction ratio, `18.4%` click misses, domain-receipt blindness, 2-generation proxy-gate Goodhart drift, and `0/16` replay-verified traces with `26.0%` consecutive duplicates).
- [**Image Triage Pilot (`CASE-STUDY-IMAGE-TRIAGE.md`)**](docs/CASE-STUDY-IMAGE-TRIAGE.md) & [**1,270-Asset Full-Corpus Triage Study (`CASE-STUDY-FULL-CORPUS-TRIAGE.md`)**](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md) — Anonymized `20`-image pilot (`p50 = 2.11 s`, `5.28×` centered cosine margin boost) scaled to a `1,270`-asset blind full-corpus run (`2,773` Free-tier calls, `0` Paid, `0` failures, `63.1%` Pass 2 rescue, `24/24` debiased Swiss Plackett-Luce tournaments, and `61`-item `100%`-crop audit).
- [**Offline Video Reasoning Negative Control (`CASE-STUDY-NEGATIVE-CONTROL.md`)**](docs/CASE-STUDY-NEGATIVE-CONTROL.md) — `2×2` `174`-question offline MP4 negative control (`GPT 6.3 Astra low + Codex` and `DeepSeek-V4.1-Flash + DSH`, each ± `Patchwork-Use`): documents `+6%` wall-time / `+20%` quota orchestration tax with zero causal gain on Codex, `-16.09 pct` tool-distraction strategy collapse (`93.68% → 77.59%`, `17` missed questions) on DSH, dual cost accounting, and `0` cloud API calls invoked.
- [**`v0.1.2` Review Retrospective**](docs/REVIEW-RETROSPECTIVE-v0.1.2.md) — Honest, evidence-backed point-by-point scorecard against the Astra Low & Astra Ultra architecture reviews (shipped vs. partially shipped vs. intentionally deferred).
- [**RFC-001: Actuation Fabric & Skill Distillation**](docs/RFC-001-ACTUATION-FABRIC.md) — Design and implementation spec for the Layer-5 Actuation Fabric.
- [**Reusable Agent Skill (`SKILL.md`)**](docs/SKILL.md) — Drop-in SOP for AI coding agents running autonomous computer-use QA, MCP workflows, and root-cause triage.
- **Community & Governance**: [**Contributing Guide**](CONTRIBUTING.md) · [**Security Policy**](SECURITY.md) · [**Code of Conduct**](CODE_OF_CONDUCT.md) · [**CI Workflow**](.github/workflows/ci.yml) · [**License (MIT)**](LICENSE).

---

## Acknowledgements & Open-Source Credits

Patchwork-Use stands on the shoulders of an extraordinary open-source and multimodal AI ecosystem:

- **[Google GenAI Python SDK](https://github.com/googleapis/python-genai)** & **Google AI Studio** — powering the 4-tier heterogeneous cloud brain (`gemini-decision-2`, `gemini-4-live`, `gemini-embedding-2`, and `gemini-robotics-er-2-preview`).
- **[MaaFramework](https://github.com/MaaXYZ/MaaFramework)** (`MaaXYZ/MaaFramework`) — cross-platform CV recognition, controller abstraction, and Pipeline v2 architecture inspiring our bidirectional bridge (`adapters/maa_bridge.py`) and declarative macro schema.
- **[ok-script](https://github.com/ok-oldking/ok-script)** (`ok-oldking/ok-script`) — MCP and background capture/actuation patterns for deterministic domain skills.
- **[llama.cpp](https://github.com/ggml-org/llama.cpp)** & the local GUI grounding VLM ecosystem (`Deixis` / `UI-TARS` / `Qwen2.5-VL`) — enabling optional zero-cloud Layer-4 local grounding.
- Core imaging, validation, OCR, browser, and virtual-display building blocks: **[FFmpeg](https://github.com/FFmpeg/FFmpeg)**, **[Pillow](https://github.com/python-pillow/Pillow)**, **[NumPy](https://github.com/numpy/numpy)**, **[Pydantic](https://github.com/pydantic/pydantic)**, **[Playwright Python](https://github.com/microsoft/playwright-python)**, **[OpenCV](https://github.com/opencv/opencv)**, **[RapidOCR](https://github.com/RapidAI/RapidOCR)**, and **[Parsec VDD](https://github.com/nomi-san/parsec-vdd)**.
- Community multimodal computer-use inspirations: **[OpenSky](https://github.com/saadkamal/opensky)** & **[FreeFall](https://github.com/walidboulanouar/freefall)**.
