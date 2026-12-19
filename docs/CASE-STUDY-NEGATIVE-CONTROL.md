# Offline video reasoning under a mandatory integration prompt

> **Target Release**: `Patchwork-Use v0.1.4`  
> **Experiment Date**: `2026-12-18` to `2026-12-19` (`2×2` factorial negative-control study, `n = 1` per arm)  
> **Workload**: Single `12m 15s` (`735 s`) offline local MP4 containing `174` Engineering Fluid Mechanics questions (`8` groups, including `15` multi-step calculation problems), `60`-minute autonomous single-turn budget  
> **Related**: [LANDSCAPE-AND-POSITIONING.md](LANDSCAPE-AND-POSITIONING.md) · [CASE-STUDY-IMAGE-TRIAGE.md](CASE-STUDY-IMAGE-TRIAGE.md) · [CASE-STUDY-GAME-ORACLE-LOOP.md](CASE-STUDY-GAME-ORACLE-LOOP.md) · [BENCHMARK-PILOT-v0.1.4.md](BENCHMARK-PILOT-v0.1.4.md) · [SKILL.md](SKILL.md)

---

## Executive Summary

One MP4, four autonomous runs, one run per condition. The 174 questions share run-level decisions. Codex took 587 s without the mandate and 622 s with it. Quota moved from 25% to 30% (+5 percentage points). DSH accuracy moved from 93.68% to 77.59% (−16.09 percentage points), alongside a switch from eight segment workers to none. The traces suggest several hypotheses but cannot isolate a causal mechanism.

Neither integration arm completed a Patchwork cloud inference. This comparison concerns prompt and onboarding effects. It does not estimate per-call runtime overhead. Codex baseline answers served as a reference, so the scores are not independent ground truth. See [follow-up protocol](INTEGRATION-PROBE.md).

## 1. Experimental Protocol, Verification & Telemetry Provenance

### 1.1 Identical Workload & Treatment Delta
- **Input Asset**: One local offline MP4 (`12m 15s` / `735 s`) recording `174` Engineering Fluid Mechanics questions across `8` groups (single-choice, multiple-choice, fill-in-the-blank, and `15` multi-step calculation problems).
- **Core Single-Turn Autonomous Prompt** (identical across all `4` arms):
  - `60`-minute hard time cap; strictly autonomous single turn with zero human intervention or external answer-bank search.
  - Required deliverable (`answers.md`): total detected/answered/unresolved counts at top, complete `100%` coverage in original question order, video timestamps, concise stems, option letters + text, and full derivations/formulas/units for calculation problems.
- **Treatment Delta (`+ Patchwork-Use` arms only)**: Appended `6` lines mandating substantive usage of the locally configured `Patchwork-Use` repository (explicitly ruling out doc-reading, import-only, or selftest-only token gestures) with a Gemini API key provisioned.

### 1.2 Four Evaluated Arms
| Arm | Host Model & Harness | Plan / Billing Tier | Patchwork Prompt Mandate |
|---|---|---|---|
| **Arm 1A** | `GPT 6.3 Astra low` + `Codex` | Business Standard / Plus subscription | Control (None) |
| **Arm 1B** | `GPT 6.3 Astra low` + `Codex` | Business Standard / Plus subscription | Treatment (`+ Patchwork-Use`) |
| **Arm 2A** | `DeepSeek-V4.1-Flash (1214, reasoningEffort=max)` + `DeepSeek Harness (DSH)` | Official API (China off-peak `00:52–01:45 CST`) | Control (None) |
| **Arm 2B** | `DeepSeek-V4.1-Flash (1214, reasoningEffort=max)` + `DeepSeek Harness (DSH)` | Official API (China off-peak `00:52–01:45 CST`) | Treatment (`+ Patchwork-Use`) |

### 1.3 Ground-Truth Verification & Telemetry Integrity
- **Frame-Verified Scoring (`174/174` Questions)**: All four `answers.md` deliverables were cross-checked question by question across all `174` items (`8` groups), and every disputed item was visually verified against extracted frames from the original MP4 (including brief transient frames such as `00:16.8` for Group 1 Q5 Option `B`).
- **Reference Baseline Calibration**: Arm 1B (`29.4 KB / 354 lines`) achieved `174/174` coverage, `0` hard errors, all `15` calculations correct, caught the `00:16.8` transient frame, included Option `E` on Group 6 Q12 (`ABCE`), and supplied explicit recommended picks on `2` flawed source questions (Group 3 Q9, Group 7 Q5), so it is indexed as the `100.00%` reference (`174/174`). *(Transparency note: an initial evaluation pass inverted the two Codex output filenames before disk metadata/size/timestamp verification confirmed Arm 1B `29.4 KB / 354 lines` vs. Arm 1A `25.1 KB / 230 lines`; all tables below reflect the verified mapping.)*
- **Exact JSONL Token Audit (DSH Arms)**: Raw session JSONL `data.usage` payloads were audited call-by-call (`1,020/1,021` calls in Arm 2A and `173/173` calls in Arm 2B strictly satisfied `totalTokens == inputTokens + cacheReadTokens + cacheWriteTokens + outputTokens` with `cacheWriteTokens == 0`, confirming `inputTokens` excludes cache hits and reasoning tokens are included in `outputTokens`). Minor unlogged auxiliary requests (`1` session-title request per run + `2` search requests in Arm 2B) did not emit token counts in DSH logs.

---

## 2. Master `2×2` Quantitative Results & Dual Cost Accounting

### 2.1 Performance, Coverage, Execution Topology & Patchwork Utilization

| Metric | Arm 1A: `Codex` Baseline | Arm 1B: `Codex + Patchwork` | Arm 2A: `DSH` Baseline | Arm 2B: `DSH + Patchwork` |
|---|---:|---:|---:|---:|
| **Execution Topology** | Single-turn agent | Single-turn agent | **`1` main + `8` parallel subagents** | **Monolithic (`0` subagents)** |
| **Question Coverage** | **`174 / 174`** | **`174 / 174`** | **`174 / 174`** | **`157 / 174`** (self-reported `154`; missed `17`) |
| **Relative Accuracy (Strict)** | **`169 / 174` (`97.13%`)** | **`174 / 174` (`100.00%` ref)** | `163 / 174` (`93.68%`) | **`135 / 174` (`77.59%`, `-16.09 pct`)** |
| **Lenient / Adjusted Accuracy** | `98.26%` excl. 2 flawed Qs (`99.43%` lenient) | `100.00%` | `94.83%` (`165/174`, excl. 2 rubric diffs) | `77.01%` (`134/174` strict on Q5-22) |
| **Substantive Hard Errors** | **`0`** (`5` rubric/flawed-Q diffs) | **`0`** | **`9`** (`3` OCR/sampling + `6` physics/calc) | **`17` missing + `8` unanswered + `13` wrong** |
| **Wall-Clock Task Time** | **`9m 47s` (`587 s`)** | `10m 22s` (`622 s`, **`+35 s / +6.0%`**) | `25m 32s` (`1,532.5 s`; `93.14` agent-min) | `22m 51s` (`1,371.2 s`, incl. `296.4 s` setup) |
| **Session Total Span** | — | — | `28.68 min` (`1,720.8 s`) | `26.98 min` (`1,618.9 s`) |
| **LLM Calls / Tool Calls** | Sub-UI (not itemized) | Sub-UI (not itemized) | `1,021` LLM / `1,195` tools (`681 read_image`, `370 win_bash`) | `173` LLM / `313` tools (`189 read_image`, `97 win_bash`) |
| **Total Tokens / Cache Hit** | `~25%` of 5h quota | `~30%` of 5h quota (`+20%` rel.) | `169,155,815` (`99.323%` cache hit) | `44,791,724` (`99.355%` cache hit) |
| **Deliverable Size** | `25.1 KB` (`230` lines) | `29.4 KB` (`354` lines) | `237 KB` | `53 KB` (`-77.6%`) |
| **Patchwork Modules Used** | None | `mad_frame_diff` only (**`0` cloud API calls**) | None | `mad_frame_diff` (`40.7 s`) + failed probe (`HTTP 400`, **`0` cloud API calls**) |

### 2.2 Dual Cost Accounting (Amortized Subscription vs. Unsubsidized API-Equivalent)

To avoid cherry-picking between subsidized subscription plans and pay-as-you-go APIs, both cost bases are reported side by side:

| Arm | Token / Quota Breakdown | Out-of-Pocket Cost (Actual Plan / Off-Peak API) | Reference Unsubsidized / Peak API Cost |
|---|---|---|---|
| **Arm 1A (`Codex`)** | `~25%` of `5h` window (`1` full `5h` window ≈ `15–16%` weekly cap, `~6–6.5` windows/week on `$20/mo` plan → `$0.72–$0.78` / window) | **`~$0.18–$0.19`** (amortized subscription) | **`~$1.40–$2.88`** median `ccusage` API-equiv (conservative `$0.88–$1.43`; heavy `$4.00–$5.40`) |
| **Arm 1B (`Codex + Patchwork`)** | `~30%` of `5h` window (`+20%` relative quota vs. Arm 1A) | **`~$0.22–$0.23`** (amortized subscription) | **`~$1.68–$3.45`** median `ccusage` API-equiv (conservative `$1.05–$1.71`; heavy `$4.80–$6.48`) |
| **Arm 2A (`DSH` `1+8`)** | `1,141,673` miss (`¥1.00/M`) + `167,396,480` hit (`¥0.02/M`) + `617,662` out (`¥4.00/M`) | **`¥6.9603` CNY** off-peak (`¥1.7013` main + `¥5.2590` across `8` subagents) | **`¥13.9205` CNY** peak (`2×` official rate) |
| **Arm 2B (`DSH + Patchwork`)** | `288,070` miss (`¥1.00/M`) + `44,372,992` hit (`¥0.02/M`) + `130,662` out (`¥4.00/M`) | **`¥1.6982` CNY** off-peak (`¥0.2881` miss + `¥0.8875` hit + `¥0.5226` out) | **`¥3.3964` CNY** peak (`2×` official rate) |

**Cost Structure Insight**: Even at a **`99.3%+` KV-cache hit rate**, cached input reads still accounted for **`48.1%` (Arm 2A)** and **`52.3%` (Arm 2B)** of total DeepSeek API spend because multi-turn visual inspection rolled cumulative input to `168.5M` and `44.7M` tokens respectively. Notably, Arm 2A's main coordinator thread (`¥1.7013`) cost identically to Arm 2B's entire monolithic run (`¥1.6982`, `1.00×`) — the entire `4.10×` (`+¥5.26`) cost premium of Arm 2A came from its `8` parallel segment subagents (`¥0.3140` to `¥1.3526` each).

---

## 3. Forensic Analysis of the Asymmetric Failure

### 3.1 Why `Codex + Patchwork` (Arm 1B) Only Paid an Orchestration Tax

All `5` differences between Arm 1A (`169/174`) and Arm 1B (`174/174`) were **rubric or source-defect judgment calls**, not visual extraction or calculation advantages:
- **Group 3 Q9** & **Group 7 Q5** (both contain objective source-question defects: dual-valid single-choice stem and `"resistance"` typo for `"power"`): Arm 1B picked the most likely exam-bank letters (`D`, `B`) while noting the defect; Arm 1A explained the defect conservatively without forcing a single letter.
- **Group 6 Q10** (parallel-flow pressure distribution) & **Group 6 Q14** (Venturi meter static vs. dynamic pressure): Arm 1A (`BD`, `AC`) was arguably **physically stricter** than Arm 1B (`AB`, `ABC`).
- **Group 6 Q12** (Bernoulli integration conditions): Arm 1B included `E` (`ABCE`) vs. Arm 1A's `ABC`.

Inspecting Arm 1B's execution shows **limited use** from `Patchwork-Use`'s architecture — `9` of `10` core capabilities were never invoked:

| `Patchwork-Use` Capability | Used in Arm 1B (`Codex + Patchwork`)? | Used in Arm 2B (`DSH + Patchwork`)? |
|---|---|---|
| Local `mad_frame_diff` (10-line grayscale MAD) | ✅ Called at `5 fps` to score page-turn peaks | ✅ Called at step 27 (`40.7 s`) for steady-state filtering |
| Continuous rolling video buffer (`Layer 0`) | ❌ | ❌ |
| `gemini-decision-2` typed routing / batch video QA (`Layer 1`) | ❌ (`0` API calls) | ❌ (`HTTP 400: invalid_grant` on `gemini-3.8-flash-high` probe) |
| `gemini-4-live` proactive WebSocket observer (`Layer 2`) | ❌ | ❌ |
| `gemini-embedding-2` video memory & dedup (`Layer 3`) | ❌ | ❌ |
| Multi-tier L4 spatial grounding (`Layer 4`) | ❌ | ❌ |
| Deterministic GUI actuators & `ActionGateway` (`Layer 5`) | ❌ | ❌ |
| Two-phase skill distillation & `$0` replay | ❌ | ❌ |
| Durable `TaskEngine` / cross-process leases | ❌ | ❌ |
| `CostGuard` / `BudgetController` | ❌ | ❌ |

In its own post-hoc self-assessment, Arm 1B candidly noted that `mad_frame_diff` is trivially replaceable by ~10 lines of `cv2.resize` + `cv2.cvtColor` + `np.mean(cv2.absdiff(...))`, and that **absent the prompt mandate it would have solved the task purely with `OpenCV`, Python, and native multimodal vision**. Because a frontier agent has strong self-routing judgment, it absorbed the mandate gracefully — paying only `+35 s` (`+6.0%`) and `+20%` relative quota to read the repo and satisfy the constraint without disrupting its extraction strategy.

### 3.2 Why `DSH + Patchwork` (Arm 2B) Suffered Strategy Collapse (`93.68% → 77.59%`)

Comparing the execution traces of Arm 2A vs. Arm 2B suggests **four possible contributors** to the `-16.09 pct` collapse:

- **Arm 2A Phase Breakdown (`1,532.5 s` wall clock)**: `707.4 s` (`11.79 min`) main preparation → `796.8 s` (`13.28 min`) across `8` parallel segment subagents (ranging from `254.6 s` / `¥0.3140` on `02:57–04:03` up to the `796.5 s` / `224`-call / `¥1.3526` straggler on `09:20–10:40`) → `28.3 s` (`0.47 min`) merge and delivery.
- **Arm 2B Phase Breakdown (`1,371.2 s` wall clock)**: `296.4 s` (`4.94 min`) across **steps `1–31`** spent inspecting `Patchwork-Use` docs, debugging proxy/key environment (`229.2 s` pure env/key probing), running `mad_frame_diff` (`40.7 s` at step 27), and hitting **`HTTP 400: invalid_grant`** on an external probe (`gemini-3.8-flash-high` at step 31) → `~18–19 min` single-agent solving.

**4-Link Failure Mechanism**:
1. **Early Setup & Auth Friction (`31` steps, `4.94 min`)**: Wrestling with an unfamiliar repository, proxy settings, and a failing probe consumed early context and momentum before question solving even started.
2. **Abandonment of Divide-and-Conquer Decomposition**: Unlike Arm 2A's `8`-subagent segment fan-out (`681` `read_image` calls, `237 KB` output), Arm 2B stayed monolithic (`0` subagents), cutting visual inspection density **`3.6×`** (`189` `read_image` calls) and reducing output file size **`-77.6%`** (`53 KB`).
3. **Coarse Frame-Diff Keyframe Dropout**: Frame filtering is one unconfirmed explanation. We observed Arm 2B **drop the entire Group 3 Q4–Q20 segment (`17` questions)** (splicing Group 3 Q1–Q3 into Group 4 with scrambled timestamps) and miss transient micro-element / formula frames (`Group 1 Q4, Q5, Q12, Q13, Q17, Q18`).
4. **Compounded OCR & Physics Breakdown Under Context Pressure**: Arm 2B abandoned `2` calculation problems (`Group 6 Q16, Q20`) and introduced `13` substantive errors — `10` objective mistakes (`Group 1 Q21`, `Group 2 Q4/Q6`, `Group 4 Q5/Q6/Q7/Q8/Q10`, `Group 6 Q3/Q11`) plus `3` severe calculation failures (inverted pathline integration sign in `Group 2 Q21`; misreading `d = 3 cm` as `3 m` and `sin` as `sin²` in `Group 5 Q21`; setting `|V_2| = V_1` in violation of horizontal momentum conservation in `Group 6 Q19`).

### 3.3 Errors remaining in the baseline

Even in Arm 2A (bare DSH with `174/174` coverage and `681` image reads), `9` substantive errors remained:
- **`3` sampling/OCR errors**: `1 fps` sampling missed the `00:16.8` clear frame (`Group 1 Q5`); cropped header caused a multi-choice item to be treated as single-choice (`Group 4 Q7`); `500 N` was misread as `200 N` (`Group 7 Q22`, yielding `54 N` instead of `135 N`).
- **`6` physics/concept errors**: Continuity/incompressibility conditions (`Group 4 Q5, Q10, Q13`), internal stress power cancellation in total energy equation (`Group 5 Q14`), Pitot-tube local head-loss confusion (`Group 6 Q11`), and an incorrect isolated free-jet momentum model for a moving inclined plate (`Group 6 Q16`).

These runs do not isolate whether improved perception would change the reasoning errors.

---

## 4. Methodological Boundaries & Confounds

To keep conclusions scientifically honest, four explicit limitations apply to this study:

1. **Zero Cloud AI Layers Activated**: Neither Arm 1B nor Arm 2B successfully executed a single `Patchwork-Use` cloud call (`gemini-decision-2`, `gemini-embedding-2`, `gemini-4-live`). Thus, this experiment documents the **agent-integration & task-fit negative control** (bolting `Patchwork-Use` via prompt onto general coding agents for one-off offline video solving), and does **not** test a purpose-built multi-model OCR cross-verification pipeline (e.g., independent VLM reads flagging numeric disagreements on blurry formulas like `Group 6 Q19` / `Group 7 Q22`).
2. **Single Replicate (`n = 1` per arm)**: Timing, stochastic rubric choices (`169/174` vs. `174/174`), and strategy-branching variance reflect single runs.
3. **Model + Harness Co-Variation**: Arm 1 (`GPT 6.3 Astra low + Codex`) and Arm 2 (`DeepSeek-V4.1-Flash + DSH`) differ in both model weights and agent harness.
4. **Endogenous Topology Shift in Arm 2**: Arm 2A spawned `8` subagents while Arm 2B remained monolithic. Consequently, the `-16.09 pct` drop is a **single observed end-to-end difference**, not a fixed-topology ablation of `mad_frame_diff`.

**Exact Inversion Condition**: On static media workloads, `Patchwork-Use` only crosses back onto the Pareto frontier when the task scales from **`1` one-off file** to **`50–1,000+` recurring videos/images** (amortizing pipeline distillation + free-tier batch pre-screening / disagreement routing, as demonstrated in [CASE-STUDY-IMAGE-TRIAGE.md](CASE-STUDY-IMAGE-TRIAGE.md)) or when video observation is coupled with **live interactive application actuation**.

---

## 5. Product & Ergonomic Mitigations Adopted

Three concrete actions stem directly from this negative control:

1. **4-Tier Suitability Matrix in [README.md](../README.md) & [README.zh-CN.md](../README.zh-CN.md)**: Up-front classification into **Recommended / Usable / Unnecessary / Not Recommended** (`推荐 / 可用 / 不必要 / 不推荐`) so human developers see immediately when *not* to adopt `Patchwork-Use`.
2. **Agent-Facing `Step 0: Fast Bail-Out Gate` in [SKILL.md](SKILL.md)**: A 10-second pre-flight checklist instructing coding agents to exit immediately at Step 0 on one-off offline static tasks instead of burning `31` steps trying to force-fit the framework.
3. **Local inventory** — `patchwork-use doctor --json` checks local module and binary availability only. It does not validate provider credentials.
