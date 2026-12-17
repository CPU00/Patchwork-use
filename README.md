# Patchwork-Use

> **A reliable computer-use runtime for AI agents — Explore → Distill → Verify → Replay (+ Recovery).**

[![Version: 0.1.3](https://img.shields.io/badge/version-0.1.3-informational.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](https://www.python.org/)
[![Topic: gemini](https://img.shields.io/badge/topic-gemini-4285F4.svg)](https://github.com/CPU00/Patchwork-Use)
[![Topic: gemini-api](https://img.shields.io/badge/topic-gemini--api-34A853.svg)](https://github.com/CPU00/Patchwork-Use)
[![Zero Local VRAM](https://img.shields.io/badge/Local%20VRAM-0%20GB-brightgreen.svg)](#core-philosophy)

**English** | [简体中文](README.zh-CN.md) | [GitHub Repository](https://github.com/CPU00/Patchwork-Use)

*Patchwork-Use is a middle-layer computer-use execution runtime for AI coding agents, QA pipelines, and desktop assistants. Explore unfamiliar applications with multimodal AI, compile verified interactions into reusable `$0` local skills, and execute them with code-enforced safety gates, cross-process control leases, and crash-resumable verification — so every expensive multimodal exploration permanently lowers the cost of future computer use.*

---

## Core Philosophy

Most computer-use agents follow a **monolithic screenshot-polling loop**: take a screenshot, ship it to a heavyweight VLM, parse brittle JSON, click one pixel, wait, repeat. That pattern breaks down on real desktop applications, rich web apps, and interactive 3D/media workloads.

**Patchwork-Use** replaces the monolith with **heterogeneous specialist orchestration**:

| Dimension | Monolithic Screenshot-Polling VLM | Patchwork-Use (Heterogeneous 5-Layer Orchestration) |
|---|---|---|
| **Local GPU / VRAM** | 4–24 GB VRAM if running local VLMs (competes with the target app) | **0 GB local VRAM** by default (cloud-first; optional local VLM fallback) |
| **Temporal Visibility** | Blind between screenshots; misses transient toast errors, flicker, and freezes | **Continuous 720p@5fps rolling video** + proactive WebSocket observation |
| **Routing & QA Latency** | Multi-second free-form text generation + fragile regex/JSON parsing | **`~812 ms`** typed `noul`/`choice`/`score` routing + **1-prefill batch video QA** |
| **Stuck-Loop Detection** | Repeats the same broken click until token budget burns out | **Native 768-D video embeddings** (`cosine >= 0.96`) + MAD frame-diff dedup |
| **Action Efficiency** | Burns VLM calls on every hotkey, menu toggle, and deterministic flow | **Deterministic-first actuators** (Win32/UIA, Playwright, ADB, HTTP RPC); surgical grounding only for novel UI |
| **Safety & Cost Control** | Unbounded token spend; OS input contention | **`dry_run_input=True` default**, `InputMutex`, `KillSwitchMonitor`, hard USD circuit breakers |

---

## Prerequisites & Drop-In Substitutability

### Default Free-First Backend Profile (Just 1 Free API Key — Zero Vendor Lock-In)

Patchwork-Use is provider-agnostic via `CapabilityRouter` (Gemini, OpenAI-compatible local/cloud endpoints, Anthropic, and local VLMs). Out of the box, its **default free-first backend profile** uses the 4-model Gemini cloud stack, requiring **at minimum ONE Google AI Studio Free API key** (`GEMINI_API_KEY_FREE` or `GEMINI_API_KEY`) with **0 GB local VRAM**:

- **Free-First with Automatic Paid Fallback**: In the default backend profile, all 4 cloud layers try `GEMINI_API_KEY_FREE` first. If a tier hits HTTP `429` / quota exhaustion / transient tier limits, Patchwork-Use automatically falls back to an optional `GEMINI_API_KEY_PAID` key (or configured OpenAI-compatible / local backends) and logs `tier_used` + `fallback_reason`.
- **Hard Spend Circuit Breakers**: Built-in `CostGuard` enforces hard USD caps (**`$2.00/session`** and **`$10.00/day`** by default) so unattended runs can never burn through a budget.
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

## `v0.1.3` Hourglass Computer-Use Runtime

Building on the 4-tier heterogeneous cloud brain and Layer-5 Actuation Fabric ([RFC-001](docs/RFC-001-ACTUATION-FABRIC.md)), **`v0.1.3`** delivers a closed-loop, vendor-agnostic **Hourglass Computer-Use Runtime**:

- **Default Closed-Loop Task Handlers & Crash-Resume Reconciliation (`runtime/`, `agents/`, `cli.py`)**:
  - `bind_default_task_handlers` wires `TaskEngine ↔ ActionGateway ↔ MCP/CLI` out of the box with `OutcomeVerifier`-backed `external_write` reconcilers so interrupted side-effecting steps never silently double-execute across restarts — verified end-to-end across real subprocess restarts in `examples/mcp_crash_resume_e2e.py`.
  - SQLite WAL `EventStore` + `TaskEngine` (`Mission → Task → Step → Attempt`) + unified `BudgetController`.
  - **11-tool stdio JSON-RPC 2.0 `PatchworkMcpServer`** (`patchwork-use mcp`) with canonical underscore tool names (`computer_observe` .. `policy_inspect`, compliant with Gemini CLI / Codex CLI, plus backward-compatible dotted aliases) + `CodingAgentDelegate` + machine-readable JSON CLI (`patchwork-use task|skill|incident ...`).
- **Cross-Process Desktop Control Lease (`CrossProcessLeaseStore`)**: Lightweight SQLite WAL lease store wired into `ActionGateway` and `patchwork-use mcp`, preventing cursor, keyboard, and foreground-window contention across concurrent stdio MCP clients (`Codex`, `Gemini CLI`, `Claude Code`).
- **Thin Stable 8-Verb Public Python SDK (`PatchworkRuntime`)**: Clean, stable Python facade (`observe`, `inspect`, `execute`, `verify`, `run_skill`, `submit_task`, `resume_task`, `cancel`) over the Hourglass Runtime — see the Python Quickstart below.
- **Unified Narrow Waist & Security Firewall (`core/gateway.py`, `core/policy.py`)**: Every single action—whether from `SkillAdapter`, `MacroRunner`, `PlaywrightAdapter`, `gemini-4-live`, CLI, or MCP—flows through `ActionGateway` + `ControlLease` + `WorldStateStore`, enforcing **8 hard gates (Gate 0 `SecurityPolicyEngine` + 7 runtime gates**: stale foreground window, expired deadline, revoked lease, cancelled thread, mode lock, dry-run gate, and budget guard), paired with `PerceptionConflictGuard` to block blind actuation when UIA/DOM state conflicts with live pixels/OCR.
- **Verified Skill Compiler, 4-Layer Memory & Bundled [`skills_catalog/`](skills_catalog/README.md) (`skills/`, `memory/`)**:
  - Two-phase skill distillation (`Explore → Candidate → OutcomeVerifier → Verified → $0 Replay → Single-Step Drift Self-Healing`) with bidirectional MaaFramework Pipeline v2 export.
  - 4-layer `MemoryManager` (Working + Episodic + Semantic FTS5 + Procedural) paired with 5-signal `MultiSignalStuckDetector`.
  - **8 verified distilled skills** in [`skills_catalog/`](skills_catalog/README.md) (`desktop_save_as_document`, `browser_web_form_and_export`, `windows_app_launch_and_healthcheck`, `git_ci_build_verify_loop`, `excel_csv_table_cleanup_and_export`, `browser_download_and_pdf_archive`, `ide_search_replace_and_run_tests`, `desktop_batch_screenshot_and_archive` — each with `.skill.json` + `.maa.json`), backed by machine-readable provenance in [`skills_catalog/records/`](skills_catalog/records/) and [`skills_catalog/DISTILLATION-LOG.md`](skills_catalog/DISTILLATION-LOG.md).
- **Multi-Tier L4 Grounding Ladder (`core/grounding.py`, `providers/`)**: Breaks the 20 RPD spatial-grounding ceiling via Tier 4b `SoMGridGrounder` (`gemini-decision-2` 10K RPD + `gemini-4-live` UNLIMITED RPD via SoM box choice & 2-pass `4×4` grid zoom) → Tier 5a `CapabilityRouter` multi-model free pool (`gemini-robotics-er-2-preview` → `gemini-4-hydrogen` → `gemini-2.5-flash` → OpenAI-compat VLMs) → Tier 6 local `Deixis` → opt-in low-frequency `CliAgentProvider` (`tier="fallback"`).
- **Provider-Agnostic Routing & Real-Time Control (`providers/`, `perception/`, `capabilities/`)**:
  - `CapabilityRouter` across Gemini Free/Paid, OpenAI-compatible local/cloud endpoints, and Anthropic — with `local_only` privacy mode, HTTP `429` cooldown, and strict side-effect non-retry.
  - `AdaptiveFrameRouter` (3-way fan-out + ring buffer + burst sampling) and 3-channel `InterruptionController` (`stop_speaking` / `stop_thinking` / `stop_acting` + `observe`/`coach`/`copilot`/`autopilot`/`teach` interaction modes).
  - Priority-ordered `CapabilityRegistry` (`P0 API/CLI → P1 Browser → P2 UIA → P3 Verified Skill → P4 CV/OCR → P5 VLM → P6 SendInput`) with built-in `CliCapabilityAdapter` and `DesktopUiaCapabilityAdapter`.
- **Layer-5 Actuation Fabric (`core/coords.py`, `core/grounding.py`, `core/distiller.py`, `adapters/`, `macros/`)**: 6-space geometry engine (`VirtualDesktopPx` → `RelativeAnchor`), 7-tier `AutoCoordinateResolver`, `LearnedAnchorCache` (`$0` `<5 ms` local FFT NCC replay), modern Win32 `SendInput` HAL, bidirectional `MaaFramework` bridge, zero-dep `MacroGraph` engine, and `PlaywrightAdapter`.

---

## Empirical Quota & Latency Benchmarks (Default Gemini Free-First Profile)

> Reference measurements for the **default Gemini Free-First backend profile** on **720p@5fps** rolling video clips over standard broadband with hardware H.264 encoding. Actual latencies vary by region, network conditions, and substituted providers.

| Layer | Model / Component | Routing Policy | Free Quota / Reference Cost | Empirical Local Latency |
|---|---|---|---|---|
| **Layer 0** | `ffmpeg` (`h264_amf` / `h264_nvenc` / `libx264`) | Local | Unlimited / `$0` | Real-time encoding (`720p@5fps`) |
| **Layer 1A** | `gemini-decision-2` (Single Frame) | Free → Paid | Free 10K RPD / Paid 140K RPD (`$0.10/1M in`, `$0 out`) | **`~812 ms`** (warm typed route) |
| **Layer 1B** | `gemini-decision-2` (Video Clip) | Free → Paid | Same as above (15–100+ assertions / 1 prefill) | **`~2,510 ms`** (batch video QA) |
| **Layer 2** | `gemini-4-live` (Proactive Video) | Free → Paid | **Free UNLIMITED RPD** | **`~2,352 ms`** (initial WS handshake, persistent thereafter) |
| **Layer 3** | `gemini-embedding-2` (Native Video) | Free → Paid | Free 1K RPD (`<=120s` clip → 768-D MRL) | **`~1,356 ms`** (video embedding) |
| **Layer 4** | `gemini-robotics-er-2-preview` | Free → Paid | Free **20 RPD** → Paid fallback (or local VLM) | **`1,881–2,984 ms`** (spatial grounding) |

---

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

# Optional: OpenAI-compatible local VLM fallback for Layer 4
# PATCHWORK_LOCAL_VLM_BASE_URL=http://127.0.0.1:8080/v1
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
```

### 4. Python SDK Quickstart (`PatchworkRuntime` 8-Verb Facade)

```python
from patchwork_use import PatchworkRuntime

rt = PatchworkRuntime(dry_run=True)  # safe by default; SQLite WAL lease + TaskEngine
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

## Safety First

Patchwork-Use is designed for safe, auditable automation by default:

- **`SecurityPolicyEngine` (Gate 0, Code-Enforced)**: Enforces 5 `OS-Harm`-grounded rules inside `ActionGateway` and `CliCapabilityAdapter` before any side effect runs — workspace path confinement, sensitive credential/system path denylist, dangerous shell command denylist, untrusted-source taint blocking (`external_write`, `shell_exec`, `credential_access`), and prompt-injection sanitization.
- **`PerceptionConflictGuard`**: Detects UIA/DOM vs. live pixel/OCR conflicts (e.g., stale accessibility trees masked by visual modals) and blocks blind actuation until visual re-grounding resolves the discrepancy.
- **`dry_run_input=True` by Default**: All keyboard and mouse actuation is simulated and logged unless you explicitly opt in to live OS input.
- **`InputMutex` Single-Token Exclusivity**: At most one subsystem (a deterministic `SkillAdapter` OR the live VLM observer) may hold the input token at any moment—preventing cursor fights and race conditions.
- **`KillSwitchMonitor` Physical Override**: Pressing **`Esc×2`** within 600 ms or physically moving the mouse beyond the safety threshold immediately transitions the Arbitrator to `MODE_HUMAN`, revoking all synthetic input until you explicitly resume.
- **`CostGuard` Circuit Breakers**: Tracks real-time token usage per tier and halts streaming/inference automatically at **`$2.00/session`** or **`$10.00/day`** (configurable).
- **Read-Only Telemetry (`?mode=ro`)**: Database observers such as `ReadOnlySqliteObserver` open target SQLite databases strictly in read-only URI mode (`file:...?mode=ro`), guaranteeing zero mutation of application state.

---

## Documentation

- [**Changelog (`CHANGELOG.md`)**](CHANGELOG.md) — Release history for `v0.1.0` through `v0.1.3`.
- [**Architecture & Protocol Guide**](docs/ARCHITECTURE.md) — Hourglass `ActionGateway` narrow waist, 5-layer pipeline, durable SQLite WAL `TaskEngine`, `CapabilityRouter`, `AdaptiveFrameRouter`, 3-channel `InterruptionController`, 4-state Arbitrator FSM, `gemini-4-live` WebSocket notes, and `patchwork.incident_bundle/v2`.
- [**Adapter, Capability & Telemetry Guide**](docs/ADAPTERS.md) — Priority-ordered `CapabilityRegistry` (`P0 → P6`), `CliCapabilityAdapter`, `DesktopUiaCapabilityAdapter`, `Win32SendInputDriver`, `MaaFrameworkAdapter`, `PlaywrightAdapter`, `MacroSkillAdapter`, `HttpRpcAdapter`, and `TelemetryProvider`.
- [**Bundled Distilled Skills Catalog (`skills_catalog/`)**](skills_catalog/README.md) & [**Distillation Provenance Log**](skills_catalog/DISTILLATION-LOG.md) — 8 verified parameterized skills (`.skill.json` + MaaFramework `.maa.json`) with machine-readable provenance records (`skills_catalog/records/`) and CLI/MCP usage.
- [**Landscape & Positioning (`LANDSCAPE-AND-POSITIONING.md`)**](docs/LANDSCAPE-AND-POSITIONING.md) — Competitive positioning across computer-use agents, grounding specialists, and durable runtimes.
- [**Benchmark Suite Design (`BENCHMARK-DESIGN.md`)**](docs/BENCHMARK-DESIGN.md) — **`Status: Pending Execution`** (`PatchworkBench v1` specification & harness design only; 0 live benchmark runs executed yet).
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
