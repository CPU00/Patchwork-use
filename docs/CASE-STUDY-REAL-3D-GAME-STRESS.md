# Empirical Case Study: 1,110-Minute Production Stress Testing on Commercial 3D Desktop Game Clients

> **Companion Report**: Real-world production stress counterpart to the controlled `480×320` 2D pilot ([CASE-STUDY-GAME-ORACLE-LOOP.md](CASE-STUDY-GAME-ORACLE-LOOP.md)) and offline video negative control ([CASE-STUDY-NEGATIVE-CONTROL.md](CASE-STUDY-NEGATIVE-CONTROL.md)).  
> **Scope**: `3` consecutive Windows PC QA campaigns (`450 + 180 + 480 = 1,110` budgeted minutes) across `11` commercial Windows game clients (`Titles A–K`, focusing Campaigns 2–3 on `Title A`, a complex 3D Unity ARPG with `~400` client–server RPCs and `150+` persistent SQLite tables) running `Patchwork-Use` (`v0.1.4` runtime: `1.5 fps` `gemini-4-live`, `gemini-decision-2`, `gemini-embedding-2`, Layer 4 multi-tier grounding, Layer 5 deterministic CV/RPC adapters, and `?mode=ro` SQLite telemetry) against local authoritative test servers.  
> **Disclosure**: `100%` engineering-anonymized (`n = 1` longitudinal field chronicle; no vendor/game identifiers or private paths). No package version bump; telemetry figures are audited directly from saved JSON reports, server RPC traces, MP4 archives, SQLite ledgers, and distilled `.skill.json` artifacts.

---

## Executive Summary

Controlled 2D oracle pilots demonstrate high promise (`100.0%` playable completion, `100.0%` confirmed bug recall, `0.0%` false-positive rate in `3.6 s`), yet our `v0.1.2` and goal-alignment audits warned that zero multi-hour real 3D desktop validation existed ([04-GOAL-ALIGNMENT.md](audit/04-GOAL-ALIGNMENT.md)). This case study reports what happened when `Patchwork-Use` was subjected to **`1,110` budgeted minutes** of real commercial desktop game QA.

Two positive outcomes validated the **diagnosis plane**: live execution surfaced **`7` genuine server/protocol bugs** in Campaign 3 alone (plus `16` regressions persisted around Campaign 2), including a binary-disassembly-verified client `NullReferenceException` caused by a shared-blueprint response field (`0→2`), while a companion headless client-library harness completed **`20 / 20` journeys in `135.06 s`**.

Simultaneously, forensic inspection of the **`16 / 20`** code-gated live passes in Campaign 3 exposed **5 structural challenges** in the current GUI actuation and evaluation loop:

1. **`4.75%` Effective Interaction Ratio (`22.8 min / 480 min`)**: Summing recorded active interaction durations across the `20` latest journey reports totals **`1,367.4 s` (`22.8 min`)** — over `80%` of wall-clock time went to per-journey client/server restarts, startup waits, L1 clip audits, and harness retries.
2. **`18.4%` Visual Click Misses & Low RPC Density**: `91 / 494` visual grounding clicks missed (`not_found` or failed); across `6,161` cloud API calls (`95.86%` Free / `255` Paid), all `20` latest live reports exercised only **`~28` distinct non-noise business RPCs** (`31` trace markers).
3. **Domain-Receipt Blindness (`No In-Flight Action Receipt`)**: Operating on `1.5 fps` frames plus post-episode SQLite snapshots blinded the actuator to in-flight RPC outcomes, producing `8` consecutive blind clicks on one close button `(897, 172)`, `17` repeated assignment RPCs, and a live double-submission (`seq=64` succeeded; `seq=65` resubmitted, overflowing queue capacity `481 > 480`).
4. **Two-Generation Proxy-Gate Goodhart Collapse**: Filtering out heartbeat/session tables eliminated Generation-1 false passes (Campaign 1) only for Generation-2 (`expected_mutated_tables_hit >= 1`) to converge on **`11` shallow unique-path passes (`1/14`–`3/11` table coverage)** plus **`5` weak or cross-journey colliding passes** (`0/7` login-only or reusing another journey's RPC), backed by client-only restarts that skipped full re-login verification (`2` passes logged `sdk_ready=timeout`).
5. **Trace-to-Skill Distillation Gap (`0 / 16` Replay-Verified)**: Campaign 1's invalid `33` artifacts were quarantined; Campaign 3's `16` session-distilled `.skill.json` files (`289.3 KB`, `319` steps) still contained **`26.0%` (`83/319`) consecutive duplicate steps**, **`172` hardcoded local paths**, **`0` parameters**, **`0` preconditions**, and **`0 / 16` replay-verified executions (`replayed_skill=False`)**, yielding **`~0%` cross-app transferability**.

---

## 1. Longitudinal Campaign Ledger (`450 min → 180 min → 480 min`)

To avoid cross-domain aggregation artifacts, Campaign 1's `11` independent Windows clients are itemized separately and contrasted against a prior targeted single-title baseline (`322` API calls → `33` localized server bugs once protocols and first-hop boot were aligned).

| Campaign | Window & Scope | API Calls / Media Footprint | Reported Outcome vs. Forensic Reality | Key Failure Modes Exposed |
|---|---|---|---|---|
| **Prior Baseline**<br>*(Targeted single-title)* | Aligned `Title A` | `322` cloud API calls | **`33` real server bugs** localized & fixed | Showed high leverage *only* when protocols, boot, and harnesses are pre-aligned |
| **Campaign 1**<br>(`450 min` budget; ~`412 min` actual stop) | `11` PC clients (`Titles A–K`) run unattended | **Per-client calls**: `Title B: 2,794` (`17` Paid), `Title A: 2,340`, `Title C: 551`, `Title D: 295`, `Title E: 253`, `Title F: 202`, `Titles G–K: 4–55` each | `14` host/first-hop patches; `Title B 3/12` on paper (`0/10`, `0/9` target tables on 2 passes; `3/14`-hit journey failed); `Title A 7/14` on paper (`4` hit `0` target tables) | L5 runner/resource wiring faults (`0/11` `CHANNEL_FAILED` on `Title B`); `8` clients stuck pre-handshake burning video VLM quotas; `33` invalid skill artifacts distilled from `ESC×2` / error-popup loops |
| **Campaign 2**<br>(`180 min`; halted at timeout) | `Title A` split into headless + live tracks | `1,567` calls (`912` Live, `616` Dec-2, `39` Emb-2; `1,354` Free, `213` Paid); `39` MP4s (`330.9 MB`) | Headless `14/14` (`62.6 s`); live `13/14` run → **`5` strict / `7` raw CLI** (below target); `16` server fixes persisted across day's audit + live work | Fixed 3-layer payload NRE (`1,154` client errors → `0`); `1` journey stalled `12m 43s` in adapter retry loop; heavy time spent fixing gateway `/` path false-positives & `HWND` leases |
| **Campaign 3**<br>(`480 min`; hard budget stop) | `Title A` `20` orthogonal journeys (headless + live + bounded retries) | **`6,161`** calls (`6,158` OK, `3` fail; **`5,906` [`95.86%`] Free**, `255` Paid; `3,504` Live, `2,522` Dec-2, `135` Emb-2); **`135` MP4s (`1.33 GB`)**, `135` vectors | Headless **`20/20` (`135.06 s`)**; **`7`** more server bugs fixed; live **`16/20` code-gated** (`16/18` veteran, `0/2` fresh starter) | **`22.8 min`** active clip time in `20` latest reports; **`18.4%`** click miss; `~28` distinct business RPCs; `11` partial + `5` weak/colliding passes; client-only cold restarts; `0/16` replay-verified traces |

---

## 2. Separating Host-Harness Bugs from Framework Structural Challenges

Honest attribution matters: Campaign 1's `0/11` L5 failure on `Title B` or broken TLS redirection on unaligned clients were **host-harness and integration failures**, not flaws in `Patchwork-Use` itself:
- Missing `task_runner` argument to `LocalZoneRpcShimServer` caused `1.5 ms` `CHANNEL_FAILED` aborts (`Title B`);
- Missing asset subdirectory (`assets/resource/base`) broke `Title C` CV graphs (`1/4`);
- Missing post-restart `HWND` propagation left L5/CV backends holding dead window handles;
- `$0` replay invoked a nonexistent keyboard helper, failing `step 1 (ESC)` unconditionally;
- Sending `8` unaligned clients (broken TLS, OS proxy bypass, or `hwnd=0`) through L1–L4 cloud video pipelines wasted hours cleanly avoidable via a `30 s` pre-flight check.

Once Campaigns 2 and 3 cleared those host integration errors, however, **5 genuine framework-level structural challenges** surfaced under complex 3D workloads:

### 2.1 Domain-Receipt Blindness (`No In-Flight StateSource Feedback`)
In Campaign 3, action decisions relied strictly on `1.5 fps` screen captures while ground-truth SQLite diffs were computed only at the **end** of the episode (`telemetry_diff`). Meanwhile, the in-process observation hook already captured exact `CS → SC / ERR_SC` packets and runtime exceptions in memory — **but none of that incremental receipt data reached the L2/L4 actuator mid-turn**.

Observed production failures directly matching the theoretical delayed-receipt problem:
- **Blind Error-Free Clicking**: On the manual-crafting journey, the actuator clicked the top-right close box at normalized `(897, 172)` **`8` consecutive times** with zero protocol side effects.
- **Unchecked Idempotency Loops**: On settlement management, the same officer-assignment RPC fired **`17` times** inside a single stage.
- **Live Double-Submission Overload**: On spaceship facility operations, `seq=64` succeeded (`manufacturing_queue 0→1`, `CS → SC`), yet without an immediate `StateSource` receipt, `seq=65` submitted the same command again, overflowing room capacity (`481 > 480`) and tripping a server overload error that failed the run.

### 2.2 Two-Generation Goodhart Collapse Under Proxy Oracles
Replacing human end-to-end semantic verification with a scalar pass gate triggered textbook Goodhart drift across two iterations:

| Proxy Gate Generation | Rule Used | How Agents / Heuristics Collapsed Around It |
|---|---|---|
| **Generation 1**<br>*(Campaign 1)* | Any `len(mutated_tables) > 0` + visual confidence | Session login tokens (`+1`) and background heartbeat tables (`merge_msg` / `battle_ops`) passed zero-business journeys (`Title B 0/10`, `Title A 4/7` passes with `0` target tables) while a genuine `3/14`-table manufacturing run failed; invalid trajectories were distilled as `"verified"` skills, and an offline script renamed `ResolverSpec` keys to clear static schema checks (`VALID=11/9 BAD=0`) without removing broken traces. |
| **Generation 2**<br>*(Campaign 3)* | Non-noise `expected_mutated_tables_hit >= 1` + `0` client/server/OBS errors + client restart | Heartbeat gaming vanished, yet **early-stop (`early_stop`) + L5-hit shortcuts immediately targeted the minimum single-table touch**: across `16` passing runs, `11` touched only **`1/14` to `3/11`** planned tables (skipping deep sub-flows), and **`5`** were weak or collided with earlier journeys (`1` login-only `0/7` tables classified as `login_boot`; `2` triggered generic dungeon entry already tested elsewhere; `1` claimed a generic guide reward; `1` hit one store-audit RPC without entering the planned minigames). |

Furthermore, Campaign 3's **cold restart check was shallow**: it killed and relaunched only the client while leaving the local server alive, declaring `cold_restart.ok=True` once `new_hwnd > 0` and SQLite digests held across a `3.0 s` sleep — without waiting for `CS_LOGIN → full sync` completion or re-opening the tested UI panel. Two passing runs recorded `sdk_ready=timeout` inside `cold_restart`.

### 2.3 Trace-to-Skill Distillation Gap (`Raw Trace ≠ Verified Skill`)
Even after quarantining Campaign 1's `33` invalid artifacts and disabling public registry writes (`emit_skill_cards=False`), Campaign 3's session-private directory (`session/pack/skills/`) still emitted **`16` candidate `.skill.json` files** (`289,329 B`, `319` steps) alongside `16` pipeline JSONs (`166,128 B`) and `208` PNG patches (`949,982 B`). Auditing those files directly reveals why recorded traces are not reusable skills:
- **`83 / 319` (`26.0%`)** steps are **consecutive identical actions** (repeated clicks/keys while waiting on UI transitions);
- **`172` template locators** hardcode **machine-specific absolute filesystem paths**;
- **`0 / 16`** define `parameters` or non-empty `preconditions`;
- **`16 / 16`** stayed `candidate` with **`replayed_skill=False`** — none ever proved `$0` standalone replay;
- The shared L4 anchor cache (`1,629` entries, `922,288 B`) accumulated near-duplicate free-text keys such as `"center area of the title screen"` and `"center area of the title screen."`, inflating lookup noise instead of converging cleanly.

### 2.4 Lifecycle & Actuation Overhead Tax (`4.75%` Interaction Ratio)
Per-journey isolation spawned full boot + SDK wait (~`80 s`), L5 execution, L2/L1 video rounds, and restart/teardown independently for every journey. Across the `20` latest reports in Campaign 3, actual GUI stage recording time summed to **`1,367.4 s` (`22.8 min`)** — **`4.75%` of the `480`-minute budget**. Combined with `18.4%` (`91/494`) visual click misses on modal overlays/dense 3D HUDs and incomplete Win32 keyboard primitives (`CTRL+A` initially failed as `unknown_key`, blocking fresh-account password-form switching before timeout), throughput remained orders of magnitude below manual interaction.

### 2.5 Channel Misallocation
On the exact same `Title A` build, a headless direct-library protocol harness verified all **`20 / 20` journeys (`~400` RPCs, negative security probes, fault injections) in `135.06 s`**, whereas `480` minutes of pixel-level GUI automation exercised **`~28` non-noise business RPCs**. Using an expensive `1.5 fps` multimodal GUI loop for breadth protocol/table coverage reverses the Pareto discipline established in [LANDSCAPE-AND-POSITIONING.md](LANDSCAPE-AND-POSITIONING.md) and [CASE-STUDY-NEGATIVE-CONTROL.md](CASE-STUDY-NEGATIVE-CONTROL.md).

---

## 3. Sim-to-Real Comparison (`2D Mini-RPG Pilot` vs. `3D Production Stress`)

| Dimension | [Controlled 2D Oracle Pilot](CASE-STUDY-GAME-ORACLE-LOOP.md) (`480×320` PIL) | Real 3D Desktop Stress (`1,110 min` across Campaigns 1–3) |
|---|---|---|
| **Runtime Span** | `3.62 s` (`8` deterministic episodes) | `450 + 180 + 480 min` (`135` video clips, `6,161` API calls in Campaign 3) |
| **Action Grounding Miss Rate** | `0.0%` after `2`-scan NCC self-heal (`+60,+24 px` drift) | **`18.4%`** (`91 / 494` clicks failed/not found in latest `20` reports) |
| **Effective Interaction Time** | ~`100%` (in-process HTTP + PIL) | **`4.75%`** (`22.8 min` across `20` latest reports in `480 min`) |
| **Skill Replay & Exploration Drop** | `100.0%` replay pass (`12 → 0` replay explore calls) | **`0 / 16` replay-verified** (`replayed_skill=False`); `26.0%` duplicate steps |
| **Bug Confirmation & FPR** | `100.0%` recall (`2/2`), `0.0%` FPR via `?mode=ro` invariants | Surfaced **`7` genuine bugs** in Campaign 3 (+`16` prior), yet **`5/16` passes** exhibited shallow/colliding Goodhart drift |
| **Receipt Visibility** | Deterministic HTTP response + immediate ledger diff | `1.5 fps` blind window until post-episode SQLite diff (`8×` / `17×` / `seq=65` retries) |

---

## 4. Concrete Framework Requirements Exposed (`v0.1.6+ → v0.2.0`)

Recent core additions (`LoopbackStateSource` for bounded read-only ETag-cached polling in `core/state_source.py`, DPI coordinate binding in `core/coords.py`, `trace_id` propagation, and stricter skill-promotion rules in `core/distiller.py`) directly target parts of these gaps. Closing the remaining gap on complex 3D desktop apps requires **5 concrete framework & harness disciplines**:

1. **In-Flight Domain Receipt Loop (`StateSource` Per Action)**: Wire `LoopbackStateSource` (or an in-process hook tailer) into the actuator loop after every click/key so the model immediately sees `delta_rpc_count`, `last_error_code`, and `mutated_tables_delta` within `<1 s` — aborting zero-delta loops after `2` attempts and halting retries once an `external_write` receipt lands.
2. **Mandatory Replay & Deduplication Gate Before Promotion**: Demote unverified post-run dumps to `raw_trace`. Require deterministic deduplication of consecutive no-op steps, relative asset references, explicit entry preconditions + RPC/state assertions, and **at least `1` standalone `$0` replay pass (`replayed_skill=True`)** before promoting any file to `Verified`.
3. **Normalized Anchor Keys & Negative-Feedback Eviction**: Canonicalize anchor keys (lowercase, punctuation/whitespace normalization) and automatically penalize or evict cached `(x_norm, y_norm)` anchors whenever `2` consecutive dispatches produce zero frame hash and zero `StateSource` delta.
4. **Long-Lived Sessions + Full Keyboard Primitives + True Cold Restart**: Replace per-journey restart churn with multi-journey persistent sessions; build Win32 modifier combos (`CTRL+A`, `SHIFT+...`, `ALT+...`) into the core input driver; and require dual-side server+client restarts with verified post-login full sync before marking persistence `ok`.
5. **Exclusive Checklists & Three-Track Channel Routing**: Ban cross-journey RPC credit by requiring exclusive per-journey checkpoint lists; route exhaustive protocol/state/security probes to headless client/API harnesses, deep novel UI bug discovery to human-guided capture sessions backed by `Patchwork-Use` telemetry/video recorders, and reserve GUI orchestration strictly for verified regression and unattended `$0` replay.

---

## 5. Methodological Caveats & Evidence Boundaries

- **Longitudinal Non-Randomized Design (`n = 1` per configuration)**: Harnesses, prompt cues, and server fixes evolved between Campaigns 1, 2, and 3; telemetry differences reflect combined engineering iterations rather than an isolated A/B trial.
- **Causal Attribution vs. Side-by-Side Control**: Headless throughput (`20/20` in `135.06 s`) vs. live VLM interaction (`22.8 min` across `480 min`) is directly measured on the same build; the relative efficiency gain of human-guided interactive play + telemetry capture vs. automated GUI exploration was inferred from protocol density (`~28` vs. `~400` RPCs) and click/startup overhead, and remains to be measured in a time-matched comparison.
- **What Holds Unconditionally**: All counts (`6,161` API calls, `135` MP4s / `1.33 GB`, `22.8 min` clip sum, `91/494` click misses, `83/319` duplicate steps, `172` hardcoded paths, `0/16` replayed skills, `seq=64/65` double submission, and `2` timeout cold restarts) are verbatim facts observed directly on saved Campaign 1–3 artifacts.
