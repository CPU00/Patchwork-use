# Empirical Case Study: 1,270-Asset Blind Full-Corpus Triage, Debiased Swiss Ranking & 100%-Crop Subagent Audit

> **Status**: Completed full-corpus empirical study (`N = 1,270` active visual assets) dogfooding **`Patchwork-Use` Layer 1 (`GeminiDecision2Engine`) & Layer 3 (`GeminiEmbedding2Memory`)** alongside 4 parallel multimodal reasoning subagents (`2026-12-19`).  
> **Companion Pilot**: Extends the initial `20`-image pilot in [CASE-STUDY-IMAGE-TRIAGE.md](CASE-STUDY-IMAGE-TRIAGE.md) to a complete, unlabelled production archive — **100% anonymized, zero prior labels used, `2,773` real cloud API calls on the Free tier (`0` Paid calls, `$0.00` direct API spend)**.

---

## Executive Summary

Scaling visual quality assurance from `20` pilot images to **`1,270` heterogeneous stylized assets** exposes real operational failure modes that small benchmarks miss: Free-tier RPM ceilings, tail-latency stalls, rubric drift, slot-order bias in listwise comparisons, small-subject resolution collapse, and single-pass anatomical blind spots.

By upgrading `Patchwork-Use` Layer 1 (`evaluate_decision_batch`, `evaluate_with_escalation`, `compare_candidates`, `run_swiss_comparison`, `timeout_s`, `free_only=True`, Windows-safe atomic usage accounting) and Layer 3 (`embed_image_visual`, `truncate_and_normalize`, `match_centered_prototypes`, `cluster_near_duplicates`), we ran a complete **Stage 0 → 1A → 1B (Pass 1 + Pass 2) → 1C → Stage 2–3** cascade across all `1,270` assets with **`0` Paid calls and `0` logged failures**:

1. **Zero-Cost Full-Corpus Throughput (`2,773` Free Calls, `$0.00`)**:
   - `Stage 1A` (`gemini-embedding-2`, `768-D`, OCR-safe visual prompt): After discovering a strict **100 RPM** Free-tier burst ceiling, pacing workers at **`0.78 s/req` (~77 RPM)** achieved **`240/240` (`0` errors, `0` 429s)** at **`p50 = 967 ms` / `p95 = 3.05 s`**, completing `348` core character/sheet vectors + `922` local dHash clusters.
   - `Stage 1B` (`gemini-decision-2`, `timeout_s=40.0`, JSONL crash-resume): Completed **`1,270/1,270` Pass 1 (`900px high`)** calls at **`p50 = 1.24–1.53 s`** plus **`260/260` Pass 2 (`2048px ultra_high`)** escalations with **`0` failures** despite occasional server-side `55–60 s` tail spikes.
   - `Stage 1C`: Completed **`82/82` reference-anchor calibrations** (`evaluate_against_reference`) and **`24/24` position-debiased tournaments** (`reverse_2` cyclic half-shift + `circular_full` final + 2-round Swiss Plackett-Luce) across `276` Free calls (`0` errors).
2. **Automatic Pass 2 Escalation Rescued `63.1%` (`164/260`) of Borderline / Small-Subject Assets**:
   - Re-evaluating gray-zone and small-face multi-panel / full-body items at native `2048px` with `resolution="ultra_high"` promoted **`164/260` (`63.1%`)** cleanly to `pass` (including **`4`** items rescued from Pass 1 `auto_reject`), confirmed `11` hard rejects, and kept `85` in gray review.
   - Final full-corpus Stage 1 routing: **`1,024 pass` (`80.6%`) | `170 escalate_gray` (`13.4%`) | `76 auto_reject` (`6.0%`)**, with **`28/28` (`100%`)** canonical anchor/wallpaper baselines passing cleanly.
3. **Stage 1 High-Precision Sieve + Irreplaceable Stage 2–3 100%-Crop Forensics (`N = 61`)**:
   - Four parallel multimodal subagents audited **`61` Stage 1C finalists & gray controls** across full-frame + `100%` native-pixel crops (`face`, `hands/torso`, multi-panel strips), confirming **`33` S-tier, `20` A-tier, `3` B-tier, and `5` F-tier** verdicts.
   - Stage 1 `pass` achieved **`92.98%` (`53/57`) hard-gate precision** and **`87.72%` (`50/57`) S/A quality rate**, while Stage 2 `100%` crops surfaced subtle micro-defects on **`75.44%` (`43/57`)** of Stage 1 passes (dominated by 4-digit hands `23`, crown-strand nitpicks `10`, extreme leg elongation `9`, subtle corner watermarks `5`, and single-cell multi-panel eye-color errors `3`) and rescued **`75.0%` (`3/4`)** of gray edge controls.

---

## 1. Anonymized Corpus Composition & Rubric Separation (`N = 1,270`)

All `1,270` active production assets were screened completely blind from scratch (zero reliance on historical tags) and deterministically routed in Stage 0 (`$0` local Python, `22 s`) into **4 strictly non-overlapping evaluation rubrics** and **6 specialized `Decision 2` packs**:

| Rubric Kind | Count | Decision 2 Pack(s) | Hard-Gate Scope (Atomic `noul` Only) |
|---|---:|---|---|
| **Character Anchor / Portrait / Sheet** | `659` | `PACK_CHAR` (`588`), `PACK_MULTIWORLD` (part), `PACK_DUAL_TRIO` (part) | Subject A (silver-white + viewer-left red / viewer-right gold heterochromia), Subject B (straight snow-white, no crown strand, dual crimson eyes; plus Disguise variant exception `6` items), Subject C (pure white, dual sapphire-blue eyes, mature build) |
| **Character Narrative Scene** | `345` | `PACK_SCENE_CHAR` (`166`), `PACK_DUAL_TRIO` (`124`), `PACK_MULTIWORLD` (part) | Technical integrity + subject consistency + cast count & distinct identity separation (`2`-subject / `3`-subject) |
| **Empty Environment Scene** | `245` | `PACK_SCENE_EMPTY` (`245`) | Architectural perspective + **no stray human figure** + no gibberish text/watermark (zero character-soul criteria) |
| **Standalone Wardrobe Flat-Lay / Mannequin** | `21` | `PACK_WARDROBE` (`21`) | Garment structural integrity + **no living human face/skin/limbs** + no garbled trademarks (zero character-soul criteria) |
| **Alternate-World AU Subset** (embedded across char/scene) | `126` | `PACK_MULTIWORLD` (`126`) | **AU-safe technical & coherence gates only** — never gated by main-story hair/eye rules |

> [!IMPORTANT]
> **Operational Lesson — Programmatic Spec Loading Prevents Rubric Drift**: Prior to running Pass 2 and Stage 1C, cross-checking the canonical specification files against draft prompts caught an eye-color/hair-color spec mismatch on two secondary subjects plus `14` flat-lay wardrobe sheets initially grouped under character portraits. Pruning only the affected checkpoint entries and re-running them (`free_only=True`) preserved `791` already-valid Pass 1 evaluations and immediately brought canonical anchor pass rate to **`28/28` (`100%`)**. Production pipelines MUST parse canonical spec files programmatically rather than authoring gate text from memory.

---

## 2. End-to-End Pipeline Architecture & Measured Telemetry

```mermaid
flowchart LR
    S0["Stage 0 ($0 Local)<br/>1,270 Manifest + 64-bit dHash<br/>4 Rubrics / 6 AU-Safe Packs (22s)"]
    S1A["Stage 1A (Layer 3)<br/>Embedding 2 768-D Visual<br/>348 Core (~77 RPM) + 922 dHash"]
    S1B1["Stage 1B Pass 1 (Layer 1)<br/>Decision 2 900px high<br/>1,270/1,270 (p50 1.24-1.53s)"]
    S1B2["Stage 1B Pass 2 (Layer 1)<br/>Auto-Escalate 2048px ultra_high<br/>260/260 -> 164 Rescued (63.1%)"]
    S1C["Stage 1C (Layer 1)<br/>82 Anchor Cal + 24 Debiased<br/>Swiss / PL Tournaments (276 calls)"]
    S2["Stage 2-3 (4x Subagents)<br/>61 Finalists on 100% Native Crops<br/>33 S / 20 A / 3 B / 5 F"]

    S0 --> S1A --> S1B1 --> S1B2 --> S1C --> S2
```

### 2.1 Live Cloud API Accounting (`0` Paid Calls, `0` Logged Failures)

| Pipeline Stage | Model | Live Calls | Ok / Fail | Paid Tier | Median / Tail Latency | Key Configuration |
|---|---|---:|---:|---:|---|---|
| **Stage 1A (initial unpaced probe)** | `gemini-embedding-2` | `108` | `108` cached | `0` | `p50 = 1,174 ms` | Unpaced 6 workers hit Free **100 RPM** ceiling cleanly; `free_only=True` prevented Paid fallback |
| **Stage 1A (paced resume)** | `gemini-embedding-2` | `240` | **`240 / 0`** | **`0`** | **`p50 = 967 ms`**, `p95 = 3,052 ms` | `0.78 s/req` (~77 RPM) token pacer, `768-D` `embed_image_visual`, `timeout_s=30.0` |
| **Stage 1B (Pass 1 + Pass 2 + re-scored slice)** | `gemini-decision-2` | `2,149` | **`2,149 / 0`** | **`0`** | Pass 1 `p50 = 1,237–1,535 ms`; `p95 = 58–61 s` | `12` workers (Pass 1 `900px high`), `8` workers (Pass 2 `2048px ultra_high`), `timeout_s=40.0`, JSONL checkpointing |
| **Stage 1C (Anchors + 24 Tournaments)** | `gemini-decision-2` | `276` | **`276 / 0`** | **`0`** | `~4.5 s/call` avg (incl. multi-image 4-card calls) | `82` `evaluate_against_reference` + `9` recipe comparisons + `15` 2-round Swiss Plackett-Luce (`shift_mode="reverse_2"` / `"circular_full"`) |
| **Total Cloud Usage** | **Gemini Free Stack** | **`2,773`** | **`100%` ok (logged)** | **`0` (`$0.00`)** | — | Zero Paid API key access verified across all usage logs |

---

## 3. Empirical Findings & Best Practices Validated at Scale

### 3.1 Layer 3 (`GeminiEmbedding2Memory`) — Clustering Strength vs. Layout Dominance
- **Free-Tier RPM Pacing**: `gemini-embedding-2` enforces a sharp **100 RPM** Free-tier burst ceiling. Adding a simple `0.78 s` inter-request pacer (~77 RPM) eliminated `429` responses completely (`240/240` ok).
- **Near-Duplicate & Sub-Variant Discovery**: `cluster_near_duplicates(..., threshold=0.87, centered=True)` cleanly partitioned multi-take generation bursts — for example splitting an 8-take multi-panel recipe (`C01`) into its exact two distinct aspect/variant sub-clusters (`4 + 4`) automatically.
- **Why Embeddings Must Flag, Never Gate Identity**: Centered prototype classification (`match_centered_prototypes`) achieved **`90.83%` (`307/338`)** accuracy across single-subject assets. All `31` mismatches came from white-background multi-panel turnarounds and muted-palette variant states of Subject A whose global layout/background pulled them closer to Subject B's multi-panel anchor sheets. **Rule**: Use Layer 3 embeddings for deduplication, sub-cluster discovery, and drift alerts — delegate identity hard gates strictly to Layer 1 `Decision 2` atomic `noul` checks.

### 3.2 Layer 1 (`GeminiDecision2Engine`) — Escalation, Debiasing & Tail Resilience
- **Two-Pass Resolution Escalation (`900px high` → `2048px ultra_high`)**: Running all `1,270` images at `900px high` kept median latency around `1.3 s/image`, while lazily decoding native originals at `2048px ultra_high` strictly for `260` gray-zone and small-face items rescued **`164/260` (`63.1%`)** to `pass` (including `4` false rejects from Pass 1).
- **Position-Debiased Swiss Plackett-Luce (`run_swiss_comparison`)**: Across `15` major series pools (`8–12` deduplicated passed candidates each) plus `9` direct-generation recipes, `2`-round anti-rematch Swiss 4-tuples paired with `shift_mode="reverse_2"` (`K//2` cyclic half-shift) and `TIE_FALLBACK_KEY="tie_indistinguishable"` ranked hundreds of passed assets into a sharp `61`-item finalist shortlist using only `194` comparison calls (`~12` calls per 12-item pool).
- **Tail-Stall Resilience**: Free-tier `gemini-decision-2` exhibits occasional `55–60 s` server-side tail spikes (`p95 ≈ 60 s` vs `p50 ≈ 1.3 s`). Combining `timeout_s=40.0`, bounded retries (`max_retries=2`), `8–12` concurrent workers, PID/thread-scoped Windows-safe atomic usage writes, and per-item JSONL checkpoints (`evaluate_decision_batch`) delivered **`2,425/2,425` (`100%`)** completion with zero manual restarts.

### 3.3 Stage 1 vs. Stage 2–3 Confusion Matrix & Hidden-Defect Forensics (`N = 61`)

Four parallel multimodal subagents audited all `61` finalists & gray edge controls on both full frames and `100%` native-pixel crops (`face`, `hands/torso`, and per-panel strips):

| Stage 1B Routing | Stage 2–3 Audited | Confirmed Hard-Gate Pass | S-Tier (`90–100`) | A-Tier (`80–89`) | B-Tier (`65–79`) | F-Tier (`≤40` Gate Fail) | Any Hidden Micro-Defect at 100% Crop |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Stage 1 `pass`** | `57` | **`53/57` (`92.98%`)** | `33` | `17` | `3` | `4` | **`43/57` (`75.44%`)** |
| **Stage 1 `escalate_gray` (edge controls)** | `4` | **`3/4` (`75.0%`)** | `0` | `3` | `0` | `1` | `4/4` (`100%`, incl. 1 confirmed watermark reject) |
| **Total Audited** | **`61`** | **`56/61` (`91.80%`)** | **`33`** | **`20`** | **`3`** | **`5`** | **`47/61` (`77.05%`)** |

**Breakdown of Stage 2–3 Micro-Defects Missed by Single-Pass `Decision 2`**:
- **Hand / 4-digit finger count anomalies (`23` items)**: The dominant architectural ceiling of single-pass decision models — including a systematic generator defect where a specific ringed hand rendered with 4 digits across `6` multi-panel character sheets and `8` full-body try-on renders despite `g_clean_tech ≥ 0.90`.
- **Crown-strand / small hair detail nitpicks (`10` items)**: Subtle missing, single, or occluded crown strands on full-body or multi-panel frames.
- **Vertical leg elongation / proportion stretch (`9` items)**: Full-body try-ons drifting from canonical `~7.3` heads to `~8.6–9.0` heads — invisible to holistic `noul` gates but immediately caught by Stage 2 visual proportion checks.
- **Subtle corner watermarks / glyphs (`5` items)**: Two high-craft illustrations (`M03-002`, `M04-014`) harbored faint bottom-right corner sparkle/badge watermarks caught only on `100%` crops (converting Stage 1 `pass` → Stage 2 `F`), while `1` gray control (`M06-008`) was accurately confirmed as a watermark reject.
- **Multi-panel single-cell eye-color failures (`3` items, `2` hard-gate rejects)**: On a 5-panel hair sheet (`V07-020`) and a 12-pose grid (`C09-003`), individual inner cells broke heterochromia polarity while the remaining panels passed, lifting whole-image `g_eyes` to `0.73–0.80`. **Mitigation**: Multi-panel sheets with `>4` sub-cells should either be sliced into per-panel crops before Stage 1B or always routed through Stage 2 panel-strip inspection.

---

## 4. Recommended Production Recipe (Distilled)

For any `500–5,000`-asset visual triage workload built on `Patchwork-Use`:

1. **Stage 0 (`$0` Local)**: Parse canonical spec/gate files programmatically; compute 64-bit dHash; separate mutually exclusive rubrics (characters, scenes, empty environments, flat-lays, AU variants).
2. **Stage 1A (`GeminiEmbedding2Memory`, `768-D`)**: Pace Free-tier calls at `~75–80 RPM`; use `embed_image_visual` + `cluster_near_duplicates(centered=True)` to deduplicate bursts before comparison; treat `match_centered_prototypes` strictly as a drift alert, not a hard gate.
3. **Stage 1B (`GeminiDecision2Engine`, `evaluate_decision_batch` + `evaluate_with_escalation`)**: Screen all items at `900px high` (`timeout_s=40.0`, `free_only=True`, JSONL checkpoints) using atomic `noul` hard gates + soft `score` ranking axes; auto-escalate gray-zone and small-subject items to `2048px ultra_high`.
4. **Stage 1C (`evaluate_against_reference` + `run_swiss_comparison`)**: Operate strictly inside the deduplicated Passed Pool using `shift_mode="reverse_2"` (`K//2` cyclic half-shift) + `TIE_FALLBACK_KEY` + Plackett-Luce to compress `1,000+` passed items into `~50–70` top finalists.
5. **Stage 2–3 (Parallel Subagents on `100%` Native Crops)**: Always decode native originals into `full`, `face`, `hands/torso`, and per-panel crops for final S/A certification — catching finger counts, body proportions, corner watermarks, and inner-panel drift before promoting any asset to production anchor status.
