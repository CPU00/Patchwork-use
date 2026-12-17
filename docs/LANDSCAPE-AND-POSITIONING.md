# Landscape Survey, Competitive Analysis & Strategic Positioning (`Patchwork-Use`)

> **Date**: 2026-12-17  
> **Baseline**: `Patchwork-Use v0.1.3`  
> **Purpose**: Ground `Patchwork-Use`'s ecological niche, product goal, long-term vision, and next-stage priorities in verified 2023–2026 academic literature and open-source ecosystems — explicitly separating **red ocean (do not compete head-on)** from **defensible white space** and **pre-registered hypotheses pending empirical validation**.

---

## 1. Four-Quadrant Research & Ecosystem Map

### Quadrant A · Model Routing & "Orchestration Over Scale"

| Project / Paper | Org / Authors & Year | Core Mechanism | URL | Relationship to `Patchwork-Use` |
|---|---|---|---|---|
| **Compound AI Systems** | UC Berkeley BAIR (Zaharia, Khattab, Stoica et al., 2024) | Foundational thesis: SOTA AI shifts from monolithic models to multi-component systems (models + tools + verifiers + cascades). | [bair.berkeley.edu](https://bair.berkeley.edu/blog/2024/02/18/compound-ai-systems/) | Theoretical bedrock of `Patchwork-Use`. |
| **ToolOrchestra / Orchestrator-8B** | NVIDIA & HKU (Su, Diao, Choi et al., Nov 2025) | RL-trained 8B coordinator routing tools + frontier LLMs; beats GPT-5 on HLE at ~30% cost and ~2.5× speed. | [arXiv:2511.21689](https://arxiv.org/abs/2511.21689) · [GitHub](https://github.com/NVlabs/ToolOrchestra) | Strongest empirical proof of **Orchestration > Scale**; requires RL training and targets text/tool QA rather than multimodal GUI execution. |
| **RouteLLM** | LMSYS / UC Berkeley (Ong et al., ICLR 2025) | Preference-trained routers dispatching text queries between a strong and weak LLM (>2× cost savings). | [arXiv:2406.18665](https://arxiv.org/abs/2406.18665) · [GitHub](https://github.com/lm-sys/RouteLLM) | **1D vertical text routing** (cheap vs. strong); `Patchwork-Use` routes **horizontally across orthogonal modalities**. |
| **MasRouter** | Yue, Zhang et al. (ACL 2025) | Cascaded controller jointly selecting collaboration mode, agent roles, and per-role LLM backbones. | [arXiv:2502.11133](https://arxiv.org/abs/2502.11133) · [GitHub](https://github.com/yanweiyue/masrouter) | Learned text multi-agent topology router; `Patchwork-Use` binds modality-native capabilities without training. |
| **FrugalGPT** | Stanford (Chen, Zaharia, Zou, 2023/2024) | Prompt adaptation, caching, and sequential cheap→expensive text LLM cascades (up to 98% cost cut). | [arXiv:2305.05176](https://arxiv.org/abs/2305.05176) · [GitHub](https://github.com/stanford-futuredata/FrugalGPT) | Inspires Free-first escalation; sequential text cascades add latency if applied blindly to GUI steps. |
| **Sakana TRINITY & Fugu / Fugu-Ultra** | Sakana AI (Dec 2025; Jun 2026) | `TRINITY` evolves a 0.6B hidden-state coordinator (Thinker/Worker/Verifier); `Fugu` exposes a trained multi-agent DAG behind **one single API facade** (SWE-Bench Pro, Terminal Bench). | [TRINITY 2512.04695](https://arxiv.org/abs/2512.04695) · [Fugu 2606.21228](https://arxiv.org/abs/2606.21228) · [GitHub](https://github.com/SakanaAI/fugu) | Closest conceptual cousin in "Multi-Agent System as a Single Facade", but text/code/terminal-only over paid frontier pools; zero multimodal GUI/Free-tier focus. |
| **The Trinity (Multimodal Capability Router)** | arXiv (Oct 2026) | Recursive self-improvement loop with a **Capability-Aware Harness Router** assembling multimodal agent modules from task context. | [arXiv:2610.36077](https://arxiv.org/abs/2610.36077) | Validates capability-driven multimodal routing; research harness rather than local desktop runtime. |
| **When Does LLM Orchestration Pay Off?** | Leins, Pokutta et al. (Aug 2026) | Controlled study showing orchestration is **not a free lunch** — extra multi-agent hops hurt cost/latency on easy tasks. | [arXiv:2608.00685](https://arxiv.org/abs/2608.00685) | Critical discipline: prune unnecessary cloud hops; let deterministic P0–P3 layers handle routine actions directly. |
| **AutoMix / RouterBench / Hybrid LLM / LiteLLM / vLLM Semantic Router** | NeurIPS 2024 / ICLR 2024 / OSS 2024–2026 | Self-verification POMDP escalation (`AutoMix`), cost-quality Pareto benchmarking (`RouterBench`), test-time quality knob (`Hybrid LLM`), production gateways (`LiteLLM`, `vLLM Semantic Router`). | [AutoMix](https://arxiv.org/abs/2310.12963) · [RouterBench](https://arxiv.org/abs/2403.12031) · [LiteLLM](https://github.com/BerriAI/litellm) | **Borrow** Pareto benchmarking, Thompson-sampling health/quota fallbacks, and post-action verification escalation; **avoid** building another generic text proxy. |

---

### Quadrant B · Computer-Use Frameworks, GUI Grounding & World State

| Project / Paper | Org / Authors & Year | Core Mechanism | URL | Relationship to `Patchwork-Use` |
|---|---|---|---|---|
| **UFO / UFO2 / UFO³ Galaxy** | Microsoft Research (2024–2025) | Windows Desktop AgentOS: `HostAgent` + `AppAgents`, hybrid UIA+vision, unified GUI–API layer, PiP virtual desktop, MCP orchestration (`UFO³`). | [GitHub](https://github.com/microsoft/UFO) · [arXiv:2504.14603](https://arxiv.org/abs/2504.14603) | Strongest giant rival on Windows hybrid UIA+GUI; heavy Microsoft agent hierarchy vs. `Patchwork-Use`'s lightweight skill-distilling runtime. |
| **Agent S2 / S3** | Simular AI (2025) | Mixture-of-Grounding + hierarchical planning (`S2`); flat worker + parallel best-of-N rollouts + `BJudge` hitting 72.6% OSWorld (`S3`). | [GitHub](https://github.com/simular-ai/Agent-S) · [arXiv:2510.02250](https://arxiv.org/abs/2510.02250) | Best-of-N sandbox rollouts are expensive and impossible for irreversible real-world side effects; `Patchwork-Use` targets durable single-track execution with reconciliation. |
| **Cua (`trycua/cua`)** | Cua (2025–2026) | Cross-OS VM/container sandboxes (macOS/Linux/Windows), background delivery driver, `cua mcp` server. | [GitHub](https://github.com/trycua/cua) | **Complementary sandbox/plumbing layer** — `Patchwork-Use` can run atop Cua sandboxes rather than rebuilding VM infra. |
| **UI-TARS / 1.5 / 2 & OmniParser v2 & Deixis** | ByteDance / Microsoft / EschatiaLabs (2024–2026) | Native end-to-end RL GUI models (`UI-TARS-2`: OSWorld 47.5, WAA 50.6), fast vision screen parser (`OmniParser v2`), small grounding specialist with **target-refusal** (`Deixis`). | [UI-TARS](https://github.com/bytedance/UI-TARS) · [OmniParser](https://github.com/microsoft/OmniParser) · [Deixis](https://github.com/EschatiaLabs/Deixis) | **Consume as swappable grounding backends** inside `CapabilityRouter` & `AutoCoordinateResolver`; never compete on VLM pretraining. |
| **OpenAI Skydive / OpenSky / FreeFall** | OpenAI / OSS (Dec 2026) | Fast voice+screen macOS desktop copilot (`Skydive`, Dec 14, 2026) and immediate 24-hour open-source BYOM clones (`OpenSky`, `FreeFall` with MCP + safety gates). | [OpenSky](https://github.com/saadkamal/opensky) · [FreeFall](https://github.com/walidboulanouar/freefall) | **Proves thin voice/screenshot desktop wrappers have zero moat** (commoditized overnight). |
| **WebDreamer & WMA** | OSU / Orby AI / Academic (2024) | Predictive world models simulating candidate UI transitions before committing irreversible actions. | [WebDreamer](https://arxiv.org/abs/2411.06559) · [WMA](https://arxiv.org/abs/2410.13232) | Validates `Patchwork-Use`'s explicit `WorldState` + pre-commit verification for `external_write` steps. |
| **OSWorld-Verified / WindowsAgentArena / ScreenSpot-Pro / OS-Harm** | XLANG / MSR / EPFL-CMU (2024–2025) | Execution-based desktop benchmarks + **OS-Harm** (prompt injection & dangerous OS actions) + 2026 **Perception-Fusion Gap** (MLLMs trusting stale AXTree over pixels). | [OSWorld](https://github.com/xlang-ai/OSWorld) · [WAA](https://arxiv.org/abs/2409.08264) · [OS-Harm](https://arxiv.org/abs/2506.14866) | Primary evaluation targets for proving `Patchwork-Use` reliability, cost/latency Pareto gains, and code-enforced safety. |

---

### Quadrant C · Skill Distillation, Workflow Induction & Deterministic-VLM Hybrids

| Project / Paper | Org / Authors & Year | Core Mechanism | URL | Relationship to `Patchwork-Use` |
|---|---|---|---|---|
| **WALT (Web Agents that Learn Tools)** | Salesforce AI Research (Oct 2025) | Reverse-engineers website UI flows into validated, deterministic callable tools. | [arXiv:2510.01524](https://arxiv.org/abs/2510.01524) · [GitHub](https://github.com/SalesforceAIResearch/WALT) | Strongest academic parallel to `SkillCompiler` — but strictly **web/DOM only**. |
| **SkillWeaver** | OSU / CMU / Cisco (Apr 2025) | Autonomous exploration to synthesize, debug, and hone reusable executable web APIs/skills. | [arXiv:2504.07079](https://arxiv.org/abs/2504.07079) · [GitHub](https://github.com/OSU-NLP-Group/SkillWeaver) | Same explore→verify→reuse philosophy — strictly **browser/DOM only**. |
| **AWM / AppAgent v2 / AppAgentX / LearnAct** | CMU / Tencent / Westlake / ACL (2024–2025) | Induce textual workflow memory (`AWM`), mobile UI knowledge bases (`AppAgent v2`), or mobile shortcut chains (`AppAgentX`). | [AWM](https://arxiv.org/abs/2409.07429) · [AppAgentX](https://arxiv.org/abs/2503.02268) | Still invoke VLMs at runtime or stay mobile-only; none compile into zero-cost desktop CV/UIA/`MaaFramework` pipelines. |
| **Stagehand** | Browserbase (2024–2026) | Deterministic Playwright code + surgical AI (`act`/`observe`/`extract`) + cached deterministic replay + automatic `selfHeal` on DOM drift. | [GitHub](https://github.com/browserbase/stagehand) | Closest production philosophy ("deterministic replay + surgical self-healing"), but **browser-only** and server-cached. |
| **MaaFramework + MaaMCP + MAI** | MaaXYZ & community (2024–2026) | High-speed local C++/JSON CV (`TemplateMatch`/`FeatureMatch`/OCR) + Win32/ADB/Browser control + MCP exposure (`MaaMCP`). | [MaaFramework](https://github.com/MaaXYZ/MaaFramework) · [MaaMCP](https://github.com/MaaXYZ/MaaMCP) | Exact local deterministic engine `Patchwork-Use` bridges bidirectionally; lacks automated VLM-to-macro distillation, single-step drift healing, and durable SQLite WAL runtime. |
| **Playwright MCP / Windows-MCP / DesktopCommanderMCP** | Microsoft / CursorTouch / OSS (2025) | Stdio MCP servers exposing browser a11y trees, Windows UIA trees, or terminal/FS tools to Coding Agents. | [Playwright MCP](https://github.com/microsoft/playwright-mcp) · [Windows-MCP](https://github.com/CursorTouch/Windows-MCP) | Stateless primitive wrappers: no durable WAL task engine, no CV fallback on custom-rendered UIs, no skill distillation. |

---

## 2. Brutally Honest Competitive Matrix

| Capability | `Patchwork-Use v0.1.3` | `UFO2` / `UFO³` | `Agent S2/S3` | `trycua/cua` | `Stagehand` + `WALT` | `MaaFramework` + `MaaMCP` | `Windows-MCP` | `RouteLLM` / `Fugu` |
|---|---|---|---|---|---|---|---|---|
| **Horizontal multimodal capability routing (0 local VRAM, Free-first default)** | **Yes (core)** | No | Partial (MoG) | No | No | No | No | Text/code only |
| **Continuous video observation + batch video QA** | **Yes (core)** | No | No | No | No | No | No | No |
| **Full desktop + non-DOM/canvas + browser coverage** | **Yes** | Windows-heavy | Yes | Yes (VM) | Web only | Yes (CV) | UIA only | No |
| **Two-phase verified skill distillation → `$0` steady-state local macro (target)** | **Yes (core)** | No | Text memory | No | Web only | Manual authoring | No | No |
| **Single-step VLM drift self-healing on local macros** | **Yes (core)** | No | No | No | DOM only | No | No | No |
| **Durable SQLite WAL task engine + crash reconciliation** | **Yes** | Partial | No (rollouts) | Sandbox only | No | No | Stateless | No |
| **Stdio MCP Server for Coding Agents** | **Yes (11 tools)** | UFO³ | No | Yes | No | MaaMCP | Yes | No |
| **Real-world OSWorld / WAA benchmark proof** | **Not yet (gap!)** | Published | **72.6% OSWorld** | Eval hooks | WebBench | Community | No | Text benches |

---

## 3. Crystallized Ecological Niche, Goal & Vision

### 3.1 Red Ocean (Explicitly Refuse to Compete Here)
1. **Training generalist VLM / GUI grounding weights** (`UI-TARS-2`, `Gemini Computer Use`, `Anthropic Computer Use`, `OS-Atlas`) — consume them as pluggable backends.
2. **Text-only LLM cost routing or API proxies** (`RouteLLM`, `LiteLLM`, `OpenRouter`, `vLLM Semantic Router`, `Sakana Fugu`).
3. **Thin voice + screenshot desktop copilots** (`OpenAI Skydive`, `OpenSky`, `FreeFall`) — commoditized in 24 hours; zero moat.
4. **Pure browser automation SDKs** (`Browser-Use`, `Stagehand`, `Skyvern`) or **VM sandbox plumbing** (`trycua/cua`) — integrate via adapters rather than reinventing.

### 3.2 Ecological Niche (生态位)
> **"Stagehand + WALT for the entire desktop & non-DOM apps — a 0-VRAM, Free-First heterogeneous multimodal runtime that distills expensive VLM exploration into verified `$0` local UIA/CV/MaaFramework skills with single-step drift self-healing, exposed over durable SQLite WAL + MCP to any Coding Agent."**

Three interlocking pillars that `Patchwork-Use` combines into a single lightweight runtime (**ecological differentiation hypothesis**, based on our 2026 survey and subject to ongoing ecosystem tracking):
1. **Horizontal Multimodal Specialist Orchestration (not 1D text routing):** Combines continuous video streaming (`Live`), fast typed routing & batch video QA (`Decision`), native video memory (`Embedding`), and surgical spatial pointing (`Robotics-ER` / local VLM) under quota-aware Free-first economics (default backend profile, swappable via `CapabilityRouter`).
2. **Compile-Once, Replay-at-`$0`, Self-Heal-on-Drift (`Verified Skill Compiler` + Multi-Tier L4 Grounding Ladder):** Breaks the 20 RPD free grounding ceiling via `SoMGridGrounder` (`gemini-decision-2` 10K RPD / `gemini-4-live` UNLIMITED RPD) + `CapabilityRouter` multi-model pooling (`gemini-robotics-er-2-preview` → `gemini-4-hydrogen` → `gemini-2.5-flash` → OpenAI-compat VLMs → local `Deixis`), and compiles explored UI flows into permanently learned, postcondition-verified local desktop/MaaFramework skills designed for `$0` steady-state replay (with `<5 ms` component-level local FFT NCC anchor matching) and single-step auto-healing when UI drifts.
3. **Durable Execution + Code-Enforced Safety for Coding Agents (`ActionGateway` + `TaskEngine` + `CrossProcessLeaseStore` + `MCP`):** Bridges the gap between stateless MCP wrappers (`Windows-MCP`, `MaaMCP`) and heavy VM best-of-N harnesses (`Agent S3`) — giving Claude Code / Codex / Gemini CLI a crash-recoverable, cross-process lease-coordinated, conflict-checked, `OS-Harm`-resistant desktop hand-and-eye runtime.

### 3.3 North-Star Goal & Pre-Registered Hypotheses (目标与待实测假设 · 6–12 Months)
> **Calibration Note (`Status: Unbenchmarked`)**: The quantitative metrics below are **architectural targets and pre-registered hypotheses**, NOT measured benchmark results. Zero live `PatchworkBench v1` runs have been executed yet; all hypotheses are slated for empirical validation in `v0.2.0` per [BENCHMARK-DESIGN.md](BENCHMARK-DESIGN.md).

Become the **default open-source "Explore → Distill → Verify → Replay (+ Recovery)" desktop execution runtime for local Coding Agents and unattended QA**, targeting empirical validation in `PatchworkBench v1` (`v0.2.0`) against three pre-registered hypotheses:
- **Hypothesis H1 (Steady-State Cost & Latency Target)**: **≥ 80–95% cloud API cost & latency reduction** from Run #1 (exploration) to Run #2–#N (steady-state distilled deterministic replay, excluding drift-healing escalations) on real desktop & non-DOM workflows;
- **Hypothesis H2 (Reliability & Crash-Recovery Target)**: **Zero silent false-passes & zero duplicate external writes** under fault-injection and process-crash recovery;
- **Hypothesis H3 (Interoperability Target)**: **Drop-in interoperability** with `MaaFramework`, `Playwright`, Windows UIA, `trycua/cua` sandboxes, and any MCP-capable Coding Agent.

### 3.4 Long-Term Vision (愿景)
> **Every expensive multimodal exploration should permanently lower the cost of future computer use.**  
> Instead of burning frontier tokens forever to re-read the same screens, `Patchwork-Use` treats foundation models as **compilers and surgeons** — exploring unfamiliar software once, verifying real business outcomes, compiling deterministic local skills, and stepping back in only when the world drifts.

---

## 4. What to Subtract vs. What to Double Down On Next

### Stop Adding (Hold / Subtract)
- **Stop adding new abstract subsystems or wrapper packages** until the existing `v0.1.2` runtime is battle-tested on real live desktop apps.
- **Defer** Tauri/React HUD overlays, WebRTC/LiveKit media servers, Rust/PyO3 rewrites, and RL router training (`ToolOrchestra`/`Fugu`-style) until real telemetry proves a bottleneck.

### Double Down On (High-Leverage `v0.2.0` Priorities)
1. **Real-World Public Benchmark & Pareto Proof (Highest Leverage!):**
   - Build a small, reproducible **Desktop Distillation Benchmark** (5–10 real Windows / browser / canvas tasks, plus an `OSWorld-Verified` / `WindowsAgentArena` subset) measuring **Run #1 (Explore) vs. Run #2–#5 (Distilled Replay) vs. Run #6 (Injected UI Drift Self-Heal)** on a `RouterBench`-style **Success Rate vs. Cost (`$`) vs. Latency (ms)** Pareto chart against a monolithic VLM baseline — see full 4-track, 30-task blueprint, `DriftInjector` harness, and 6-archetype baseline protocol in [BENCHMARK-DESIGN.md](BENCHMARK-DESIGN.md).
2. **Real Coding-Agent MCP Dogfooding Loop:**
   - Wire `patchwork-use mcp` into daily Coding Agent workflows (code edit → build → launch app → inspect UI + logs + DB → incident bundle on failure → fix → re-verify) and fix every real OS friction point (real `pywinauto` UIA latency, real WinRT OCR, real `SendInput` edge cases, real `Perception-Fusion Gap` conflicts between stale UIA and live pixels).
3. **Code-Enforced `OS-Harm` Safety & Conflict-Checked World State:**
   - Turn `ActionGateway` + `WorldStateStore` into an explicit **reversibility & prompt-injection firewall** (untrusted screen/DOM text cannot elevate privileges or trigger `external_write` without policy approval; conflict detector flags when UIA tree disagrees with visual patch/OCR).
