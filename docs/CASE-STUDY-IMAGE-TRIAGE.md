# Empirical Case Study: Large-Scale Image Classification, Triage & Fine-Grained Visual QA

> **Status**: Completed `20`-image blinded empirical pilot on `Patchwork-Use v0.1.4` (`2026-12-17`), orthogonal to the pending desktop/MCP/OS-Harm tracks in [BENCHMARK-DESIGN.md](BENCHMARK-DESIGN.md).  
> **Scope**: Evaluating `GeminiDecision2Engine` (`gemini-decision-2`) and `GeminiEmbedding2Memory` (`gemini-embedding-2`, with `v0.1.4` corpus-mean centered cosine) head-to-head against a **Frontier Multimodal Reasoning Model** baseline on stylized illustration classification, triage, and fine-grained anatomical/compliance QA — **100% anonymized, real cloud calls (`Free` tier first, `0` Paid fallbacks)**.

---

## Executive Summary

When triaging `1,000+`-image generation batches, relying purely on a heavyweight frontier multimodal reasoning model is slow and expensive (~`28.05 s/image` sequential agent throughput, ~`103k` total tokens/image), yet relying purely on thumbnail human passes or fast typed classifiers misses fine spatial defects.

This case study measures where **`Patchwork-Use v0.1.4`** excels and where a frontier multimodal model remains essential:

1. **Speed & Zero Direct Cost**: `GeminiDecision2Engine` completed `20/20` multi-question audits on the **Free tier (`0` Paid fallbacks)** at **`p50 = 2,110 ms/image`** (**~13.3× faster** than the frontier reasoning baseline's `28.05 s/image`), while `GeminiEmbedding2Memory` (`768-D`) completed `25/25` embeddings on the **Free tier** at **`p50 = 1,264 ms/image`**.
2. **High-Precision Tier-1 Sieve**: `Decision 2` achieved **`95.0%` (`19/20`) agreement** on duplicate-subject/multi-panel collage leakage and **`85.0%` (`17/20`) agreement** on high-contrast color-polarity gates. Meanwhile, `v0.1.4` corpus-mean centered cosine amplified cross-class identity separation **`5.28×`** (mean margin `+0.0485 → +0.2565`) and even caught a masked duplicate-clone defect (`CAL-03`) via nearest-anchor class mismatch.
3. **Clear Complementarity & Skill Distillation**: Fast single-pass decision models have an explicit ceiling on fine spatial geometry — missing **4-digit vs. 5-digit hand counts**, **left/right accessory chirality**, **body head-ratio stretching**, and **absolute left/right turn orientation** — where the frontier model achieved **`100%` (`4/4`) calibration recall** vs. `Decision 2`'s **`50%` (`2/4`)**. Conversely, once wide-frame ROI cropping is deterministic (`$0` local face/hand boxes instead of naive contrast heuristics), both components compose cleanly into a **distillable 3-stage hybrid triage skill** (`Explore → Distill → Verify → Replay`).

---

## 1. Experimental Protocol & Blinded Setup

### 1.1 Anonymized Dataset & Stratification (`seed = 20261217`)
- **Source Corpus**: `1,000` human-prescreened stylized illustration assets (`533` retained / `358` priority / `109` rejected-for-fix).
- **Target Subject Pool (`N = 419`)**: After excluding `114` background-only empty scenes, `419` non-empty retained subject images remained across 3 identity classes: **`Class A`** (`195`), **`Class B`** (`174`), and dual-subject **`Class AB`** (`50`), spanning 9 production batches.
- **Stratified Evaluation Sample (`16` Retained + `4` Blinded Controls + `5` Reference Anchors)**:
  - **`16` Retained Candidates (`IMG-01`..`IMG-16`)**: `9` `Class A`, `5` `Class B`, and `2` `Class AB`, sampled uniformly across portrait close-ups, variant states, full-body outfits, wide indoor/outdoor scenes, multi-view sheets, and stylized render treatments.
  - **`4` Blinded Known-Defect Calibration Controls (`CAL-01`..`CAL-04`)**: Drawn from the human `needs-fix` pool covering 4 orthogonal defect modes: left/right color-polarity inversion (`CAL-01`), inverted left/right turn orientation (`CAL-02`), unintended duplicate-subject cloning (`CAL-03`), and garment silhouette + proportion/hand deviation (`CAL-04`). Filenames and human notes were stripped from all models.
  - **`5` Canonical Reference Anchors**: High-grade visual references (`2` `Class A`, `2` `Class B`, `1` `Class AB`) for pure-image vector similarity evaluation.

### 1.2 Input Presentation & Fair Comparison Design
- **Patchwork `GeminiDecision2Engine` (`gemini-decision-2`)**: Received one composite 3-panel high-res JPEG sheet per item (`Panel 1: FULL | Panel 2: UPPER DETAIL | Panel 3: MID/HANDS DETAIL`) alongside canonical class rules and `10` structured questions (`noul` booleans, `choice` enums, `1–5` accuracy score, and 4-tier verdict `pass_S / pass_A / minor_B / fail_F`).
- **Patchwork `GeminiEmbedding2Memory` (`gemini-embedding-2`, `768-D`)**: Embedded pure full-frame JPEGs (`text=""`, zero prompt leakage) into SQLite and evaluated raw cosine similarity vs. `v0.1.4` `centered_cosine_similarity` (`all`-pool leave-one-out corpus mean).
- **Frontier Multimodal Reasoning Baseline**: Two parallel high-reasoning multimodal audit agents inspecting all `3` separate high-res JPEGs (`full`, `upper-detail`, `mid-detail` = `60` image reads total across `20` items) against the same specification rubric, completely blind to human tags and Patchwork outputs.

---

## 2. Measured Latency, Throughput & Cost Telemetry

All timing and token figures below come directly from recorded API usage logs and agent session transcripts:

| Evaluation Channel | Model / Engine | Volume | Success & Quota Tier | Latency per Item | Total Wall Time & Token/Spend Footprint |
|---|---|---|---|---|---|
| **Patchwork Decision 2** | `gemini-decision-2` | `20` 3-panel sheets | `20/20` (**100% Free**, `0` Paid fallback) | **`p50 = 2,110.0 ms`**, trimmed mean `2,058.1 ms`, full mean `3,800.1 ms` (1 tail outlier `36,898.9 ms` on `CAL-04`, min `1,139.8 ms`) | `~76 s` sequential; **`$0` direct API spend** |
| **Patchwork Embedding 2** | `gemini-embedding-2` | `25` full JPEGs (`5` anchors + `20` items) | `25/25` (**100% Free**, `0` Paid fallback) | **`p50 = 1,264.1 ms`**, mean `1,471.6 ms`, range `1,030.1–4,141.4 ms` | `~36.8 s` sequential; **`$0` direct API spend**, persisted in SQLite (`768-D`) |
| **Frontier Multimodal Baseline (`2×` Parallel)** | High-reasoning VLM agents | `20 × 3` separate JPEGs (`60` reads) | `20/20` | Equivalent **`28.05 s/image`** sequential (`561.0 s` total agent work) | **`282.0 s` parallel** (`282.0 s` + `279.0 s`, `102` total steps); `269,169` fresh input + `1,701,533` cached read + `98,140` output tokens (`~103k` tokens/image) |

---

## 3. Objective Accuracy & Divergence Analysis

### 3.1 Blinded 4-Item Known-Defect Calibration (`CAL-01`..`CAL-04`)

| Control ID | Class | Ground-Truth Defect | Frontier Baseline | Patchwork `Decision 2` | Patchwork `Embedding 2` (`v0.1.4`) |
|---|---|---|---|---|---|
| **`CAL-01`** | `Class A` | Left/right eye-color polarity inverted | **`fail_F`** (caught inverted left/right polarity + head turn) | **`fail_F`** (`gate_polarity = 0.09`, `defect_p = 0.95`) — **Caught** | **Blind**: `raw = 0.957`, `centered = +0.752` (spatially invariant to left/right flip) |
| **`CAL-02`** | `Class B` | Head turned ~40° left vs. requested right | **`fail_F`** (caught inverted horizontal turn direction) | **`pass_S`** (`defect_p = 0.14`) — **Missed** | **Blind**: `raw = 0.924`, `centered = +0.576` (portrait framing dominates) |
| **`CAL-03`** | `Class B` | Unintended duplicate hybrid clone in solo scene | **`fail_F`** (caught hybrid clone + deformed prop + 4 digits) | **`minor_B`** (`count_no_cloning = 0.45`, `defect_p = 0.48`) — **Flagged** | **Caught indirectly**: nearest anchor shifted from `Class B` to dual-subject `Class AB` (`margin_centered = -0.056`) |
| **`CAL-04`** | `Class B` | Silhouette too short + deviated from target cut | **`minor_B`** (caught A-line mini-cut + `~8.5`-head stretch + `3–4` simplified digits) | **`pass_S`** (`hands = normal`, `defect_p = 0.17`) — **Missed** | **Blind**: `raw = 0.884`, `centered = +0.514` |
| **Recall** | — | — | **`4/4 (100%)`** | **`2/4 (50%)`** | **`1/4` (indirect anomaly via anchor mismatch)** |

### 3.2 Head-to-Head Dimension Agreement (`16` Retained & `20` Total)

| Dimension Compared (`Decision 2` vs. Frontier Baseline) | Retained Sample (`N = 16`) | All Evaluated (`N = 20`) | Empirical Interpretation |
|---|---:|---:|---|
| **Subject count / anti-cloning / anti-collage** | **`15/16 (93.8%)`** | **`19/20 (95.0%)`** | Strongest `Decision 2` signal; reliably catches multi-panel leaks & twin clones |
| **High-contrast color-polarity gate** | **`14/16 (87.5%)`** | **`17/20 (85.0%)`** | Sensitive to inverted dual-color pairs (`CAL-01`, `IMG-09`), insensitive to turn rules |
| **Body proportion & outfit coherence** | `10/16 (62.5%)` | `13/20 (65.0%)` / `12/20 (60.0%)` | Fast classifier rarely catches `7.0` vs. `8.5`-head leg elongation |
| **Coarse triage agreement (`pass S/A` vs. `flag B/F`)** | `10/16 (62.5%)` (`F1 = 0.727`) | `12/20 (60.0%)` (`Precision = Recall = F1 = 0.714`) | Useful as an asymmetric fast rejector, insufficient as final pass gate |
| **Hand / finger defect binary** | `8/16 (50.0%)` | `10/20 (50.0%)` | **Major blind spot**: `Decision 2` scored 4-digit hands in `IMG-04/05/07/08` as `normal` |
| **Fine crown silhouette gate** | `5/16 (31.2%)` | `8/20 (40.0%)` | High false-alarm noise when style/crop framing shifts |
| **Exact 4-tier verdict (`S/A/B/F`)** | `3/16 (18.8%)` | `4/20 (20.0%)` (`r = 0.035` score corr.) | Confirms coarse triage vs. fine auditing have distinct calibration scales |

> [!IMPORTANT]
> **Hidden Defect Rate Inside Human `"Retained"` Illustrations**: Even though `IMG-01`..`IMG-16` had already passed an initial human thumbnail review, inspecting full-resolution crops revealed **`8/16 (50.0%)` severe failures (`fail_F`)** and **`2/16 (12.5%)` minor issues (`minor_B`)** — dominated by 4-digit hands, inverted small-accessory handedness, mirrored reflections contradicting closed eyes (`IMG-09`), and 6-panel collage leaks (`IMG-12`). Thumbnail screening alone is structurally blind to micro-anatomy errors.

### 3.3 Full 20-Item Anonymized Evaluation Matrix

| ID | Class | Patchwork `Decision 2` | Frontier Baseline (`S/A/B/F` + Core Evidence) | `Embedding 2` (`Raw / Ctr / Margin`) | Divergence & Diagnostic Tag |
|---|---|---|---|---|---|
| `IMG-01` | `Class A` | `fail_F` (`1.64`, `def=0.80`, `3026 ms`) | `minor_B` (all hard gates pass; tight top border + stiff crown accent) | `0.964 / +0.797 / +0.929` | Over-strict `D2` (`minor_B` vs. `fail_F`) |
| `IMG-02` | `Class B` | `pass_S` (`2.99`, `def=0.13`, `1429 ms`) | `pass_A` (clean gates; minor tight top margin) | `0.931 / +0.613 / +0.595` | **Joint Pass** |
| `IMG-03` | `Class A` | `fail_F` (`1.81`, `def=0.85`, `1140 ms`) | **`pass_S`** (5-digit hand, crisp variant-state eyes/hair) | `0.850 / +0.210 / +0.155` | `D2` False Positive (unfamiliar variant-state rendering) |
| `IMG-04` | `Class A` | `minor_B` (`2.53`, `hands=normal`, `1393 ms`) | **`fail_F`** (4 digits on both hands + wrong-side accessory chirality) | `0.805 / +0.055 / -0.175` | `D2` Hand/Chirality Miss (`minor_B` vs. `fail_F`) |
| `IMG-05` | `Class A` | `minor_B` (`2.05`, `hands=normal`, `1282 ms`) | **`fail_F`** (4 digits on both hands + wrong-side accessory chirality) | `0.825 / +0.304 / +0.136` | `D2` Hand/Chirality Miss |
| `IMG-06` | `Class A` | `minor_B` (`1.76`, `hands=minor`, `1167 ms`) | **`fail_F`** (4 digits on both hands + wrong-side accessory + outer smudge) | `0.829 / +0.282 / +0.150` | Joint Flag (severity gap) |
| `IMG-07` | `Class B` | **`pass_S`** (`3.19`, `hands=normal`, `1455 ms`) | **`fail_F`** (4-digit hands on both arms + `~8.5–9`-head stretch) | `0.893 / +0.569 / +0.357` | **`D2` False Negative** (4-digit + proportion miss) |
| `IMG-08` | `Class B` | **`pass_S`** (`3.03`, `hands=normal`, `3554 ms`) | **`fail_F`** (4-digit hands + `~8.5`-head stretch + crossed ankles) | `0.853 / +0.450 / +0.141` | **`D2` False Negative** (4-digit + proportion miss) |
| `IMG-09` | `Class A` | `fail_F` (`0.69`, `eye=0.25`, `2356 ms`) | `fail_F` (sleeping real eyes contradicted by wide-open un-mirrored window reflection + looped crown strand) | `0.804 / +0.061 / +0.066` | **Joint Catch** |
| `IMG-10` | `Class A` | `fail_F` (`1.46`, `def=0.93`, `1907 ms`) | `fail_F` (missing crown accents + clipped top hands + twisted pose) | `0.802 / +0.116 / +0.129` | **Joint Catch** |
| `IMG-11` | `Class B` | `pass_A` (`2.60`, `hands=normal`, `1352 ms`) | `pass_S` (exact 5-digit gloved grip on hinged prop, clean gates) | `0.833 / +0.138 / +0.103` | **Joint Pass** |
| `IMG-12` | `Class A` | `fail_F` (`1.18`, **`cnt=0.16`**, `2138 ms`) | `fail_F` (6-panel collage leak + left-panel attribute mismatch) | `0.910 / +0.516 / +0.389` | **Joint Catch** (`D2` nailed collage leak) |
| `IMG-13` | `Class A` | `fail_F` (`1.25`, `eye=0.45`, `2768 ms`) | **`pass_S`** (clean anatomy & hands; warm backlit scene) | `0.844 / +0.254 / +0.379` | **`D2` False Positive** (wide-frame crop drift) |
| `IMG-14` | `Class B` | `fail_F` (`2.20`, `eye=0.50`, `2113 ms`) | **`pass_S`** (clean 4+1 grip, crisp attributes; stylized rain scene) | `0.854 / +0.266 / +0.258` | **`D2` False Positive** (wide-frame crop drift) |
| `IMG-15` | `Class AB` | `fail_F` (`0.78`, `prop=0.27`, `2214 ms`) | `minor_B` (identity/height valid; fingers pinch lit wick without igniter + duplicate outfits) | `0.780 / +0.014 / -0.022` | Over-strict `D2` (dual-subject framing) |
| `IMG-16` | `Class AB` | `minor_B` (`1.72`, `prop=0.34`, `2413 ms`) | **`pass_A`** (dual-subject gates & relative scale pass; tight crop) | `0.800 / +0.011 / -0.213` | Over-strict `D2` (tight dual-subject close-up) |
| `CAL-01` | `Class A` | `fail_F` (`1.21`, `eye=0.09`, `2107 ms`) | `fail_F` (inverted left/right eye polarity + wrong head turn) | `0.957 / +0.752 / +0.861` | **Joint Catch** (calibration control) |
| `CAL-02` | `Class B` | **`pass_S`** (`2.71`, `def=0.14`, `3722 ms`) | `fail_F` (wrong horizontal turn direction) | `0.924 / +0.576 / +0.582` | **`D2` False Negative** (turn direction) |
| `CAL-03` | `Class B` | `minor_B` (`2.21`, **`cnt=0.45`**, `1568 ms`) | `fail_F` (unintended hybrid duplicate clone + deformed prop + 4 digits) | `0.822 / +0.263 / -0.056` | **Triple Catch** (`Emb` flagged `Class AB` shift) |
| `CAL-04` | `Class B` | **`pass_S`** (`3.07`, `def=0.17`, `36899 ms`) | `minor_B` (short skirt deviation + `~8.5` heads + `3–4`-digit hands) | `0.884 / +0.514 / +0.366` | **`D2` False Negative** (proportion + tailoring) |

---

## 4. `v0.1.4` Centered Cosine Embedding Analysis (`GeminiEmbedding2Memory`)

- **`5.28×` Margin Amplification from Corpus-Mean Centering**: Raw `gemini-embedding-2` cosines clustered tightly inside `[0.780, 0.964]` because shared anime-style canvas variance dominates vector direction, yielding a tiny cross-class identity margin of **`+0.0485`**. Applying `v0.1.4`'s `centered_cosine_similarity` (subtracting the global leave-one-out corpus mean) expanded mean identity margin **`5.28×` to `+0.2565`**, while preserving **`16/20 (80.0%)`** nearest-anchor class accuracy.
- **Unintended Clone Detection via Anchor Conflict**: Of the `4` class-attribution mismatches, `CAL-03` (`Class B` solo prompt corrupted by a duplicate character) cleanly matched the dual-subject `Class AB` anchor closer than solo `Class B` anchors (`margin_centered = -0.0558`).
- **Clear Architectural Boundary**: Whole-frame embeddings respond more strongly to framing/scale/lighting than local anatomical errors (`CAL` studio portraits averaged `0.8967` raw vs. `0.8485` for mixed-framing retained scenes) and cannot distinguish left/right eye-color swaps (`CAL-01`: `0.957` raw). **Takeaway**: Run embeddings on **aligned upper/face ROI crops** for class/identity checks and clustering, never as a solo pass/fail anatomy oracle.

---

## 5. Root Causes Behind Model Divergences

1. **Spatial Counting & Chirality Ceiling (`Decision 2` False Negatives)**: One-shot typed classifiers (`noul`/`choice`/`score`) excel at holistic semantic checks (collage count, gross color polarity) but do not perform multi-step coordinate inspection to count `4` vs. `5` digits on small hands (`IMG-04`, `IMG-05`, `IMG-07`, `IMG-08`), distinguish viewer-left vs. viewer-right hand accessories, or verify `7.0` vs. `8.5` head-to-body ratios.
2. **Fixable Preprocessing Crop Drift (`Decision 2` False Positives on `IMG-13`, `IMG-14`)**: The prototype built `Panel 2` in wide `16:9` scenes using a `$0` gradient-energy heuristic rather than a face detector. In richly textured backgrounds, the heuristic drifted off-subject and sliced half the face out of `Panel 2`, causing `Decision 2` to falsely fail (`fail_F`) images that the frontier baseline verified as clean `pass_S` via full-frame + mid-frame cross-referencing. Replacing gradient heuristics with a deterministic face/hand bounding-box detector fixes this cleanly.
3. **Variant & Artistic Domain Shift (`IMG-03`, `IMG-15`, `IMG-16`)**: Unfamiliar rendering states (special muted-eye variants, silhouetted dual-subject lighting) push conservative single-pass classifiers toward over-flagging (`fail_F`), whereas explicit multi-panel visual reasoning isolates benign style shifts from actual gate violations.

---

## 6. Scaling to `1,200` Images & Distillable Hybrid Skill (`Explore → Distill → Verify → Replay`)

Projecting directly from measured per-image rates (`Decision 2`: `3.80 s` mean / `2.11 s` p50; `Embedding 2`: `1.47 s` mean; Frontier baseline: `28.05 s/image` & `~103k` tokens/image):

| Pipeline Strategy (`1,200` Images) | Projected Runtime | Projected API / Token Load | Quality & Reliability Verdict |
|---|---|---|---|
| **A. Pure Frontier Multimodal Audit** | `9.35 h` (`1×` seq)<br/>`4.67 h` (`2×` parallel) | `~16.15M` uncached input + `102.09M` cached + `5.89M` output tokens | Highest precision (`100%` calibration recall), prohibitive sequential time & token cost at batch scale |
| **B. Pure Patchwork (`D2 + Emb`)** | `1.27 h` seq (`D2` p50 `42.2 min`)<br/>**`~9.5 min` (`D2`) + `~3.7 min` (`Emb`) @ `8×` async** | `Free`-first (`$0` until daily RPD cap, then low-cost automatic `Paid` fallback) | **Not standalone-ready**: misses ~50% of 4-digit/proportion defects and false-alarms on wide-crop drift |
| **C. Recommended 3-Stage Hybrid Skill Funnel** | **`~1.2–1.8 h` total** (local ROI `$0` + `~13 min` `@8×` fast sieve + targeted frontier review) | **~40%–65% reduction** in frontier tokens while preserving `100%` fine-anatomy recall | **Best engineering Pareto point** for production illustration batches |

### Recommended 3-Stage Funnel & Skill Distillation Path

```mermaid
flowchart LR
    RAW["1,200+ Raw Images"] --> S0["Stage 0 ($0 Local):<br/>Face & Hand BBox Cropper +<br/>Resolution / Collage Heuristic"]
    S0 --> S1["Stage 1 (~13 min @8x Free-First):<br/>Embedding 2 (Aligned Face ROI, Centered Cosine) +<br/>Decision 2 (count_no_cloning & polarity gates ONLY)"]
    S1 -- "Clone / Multi-Panel / Polarity Fail" --> REJ["Auto-Reject Queue<br/>(Needs Fix)"]
    S1 -- "Pass Tier-1 Sieve" --> S2["Stage 2 (Targeted Frontier Audit):<br/>Batched High-Res Inspection<br/>(5-Digit Hands, Chirality, Proportions, Turn)"]
    S2 --> OUT["Verified S / A / B / F Ledger"]
```

This pilot directly instantiates Patchwork-Use's core **`Explore → Distill → Verify → Replay`** loop:
1. **Explore**: Run a small stratified pilot (`16 + 4`) pairing Patchwork against a frontier oracle to quantify assertion-level reliability rather than guessing prompts blindly.
2. **Distill**: Freeze what worked deterministically into a reusable skill (`@capability` + `VerifiedSkill`):
   - Deterministic `Stage 0` face/hand bounding-box cropper (eliminating gradient-crop drift).
   - High-precision `Decision 2` subset schema (retaining `count_no_cloning_ok < 0.70` and `gate_polarity < 0.45`, dropping noisy `hands` / `hair_silhouette` gating at Tier 1).
   - Aligned-face `GeminiEmbedding2Memory` SQLite index initialized with `v0.1.4` corpus-mean centering.
3. **Verify**: Attach programmatic `OutcomeVerifier` gates (zero missing ROI crops, valid JSON ledger coverage, deterministic reject/escalate routing invariants).
4. **Replay**: Execute the distilled skill repeatedly over `1,000+`-image drops at minimal latency and frontier-token spend.

---

## Related Architecture & Benchmark Docs

- [CASE-STUDY-FULL-CORPUS-TRIAGE.md](CASE-STUDY-FULL-CORPUS-TRIAGE.md) — Follow-up full-corpus empirical study (`N = 1,270` blind assets, `2,773` Free-tier calls, `0` Paid calls) validating `Patchwork-Use` Layer 1 escalation/Swiss Plackett-Luce, Layer 3 RPM-paced visual embeddings, and `100%`-crop subagent auditing.
- [ARCHITECTURE.md](ARCHITECTURE.md) — Core 5-layer heterogeneous orchestration, `GeminiDecision2Engine`, and `GeminiEmbedding2Memory`.
- [SPI.md](SPI.md) — Exposing custom image-triage capabilities as `@capability` handlers with `.verify(...)` postconditions.
- [BENCHMARK-DESIGN.md](BENCHMARK-DESIGN.md) — `PatchworkBench v1` (`Pending Execution`) suite covering OS-Harm, Durable-Chaos, Distill-Amortize, and Coding-Agent-MCP tracks.
