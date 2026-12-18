# patchwork-pack-game

Generic Game Automation, Local Reflex Execution, and Multi-Signal QA Verification Domain Pack for **Patchwork-Use**.

> **Intended Scope & Responsible Use**
>
> `patchwork-pack-game` is designed strictly for **single-player games, self-hosted servers, local sandboxes, and authorized automated QA testing**. It does not target competitive multiplayer anti-cheat environments or unauthorized online services.

## Highlights

- **Pluggable Backend Abstraction (`GameBackendProtocol`)**:
  - `MaaFrameworkBackend`: lazy-imported MaaFramework (`maafw`) task & pipeline runner
  - `OkMcpBackend`: Streamable HTTP / SSE MCP adapter for ok-script compatible servers
  - `GenericRpcShimBackend`: lightweight JSON-RPC / HTTP shim backend
  - `Win32LocalBackend`: local desktop input (`Win32SendInputDriver`) + window capture
  - `InMemoryMockBackend`: zero-dependency deterministic stateful game simulator with injectable failure modes (`silent_noop_mode`, `visual_conflict_mode`, `cold_restart_rollback_mode`, `curtain_ticks`)
- **Three-Speed Execution Architecture**:
  - **Fast Reflex Loop (`<50 ms`)**: pure-local `ReflexLoopEngine` with priority interrupt preemption (black curtains, unexpected popups), multi-frame majority voting, and ROI-MAD stuck detection — zero LLM calls on the hot path
  - **Layer-4 Multi-Tier Grounding (`GameGroundingBridge`)**: `LearnedAnchorCache` → UIA / Template / OCR / SoM → `SoMGridGrounder` → budget-capped fallback, with post-click ROI-MAD confirmation and anchor promotion
  - **Code Mode & MCP v2**: 1-turn script execution via `Session.run(...)` and the standard 8-tool `PatchworkMcpV2Server` surface
- **Four-Signal QA Verification & Anti-False-Pass Gates**:
  - Read-only SQLite (`?mode=ro`) / backend state mutation diffing (`game.state_mutated`)
  - Incremental client/server log error scanning (`game.telemetry_clean`)
  - Cold-restart persistence checks (`game.cold_restart_persisted`)
  - `EvidenceFusion` visual-vs-semantic conflict detection (`game.no_visual_telemetry_conflict`)
  - 5-layer architecture compliance verification (`game.architecture_compliant`)
  - Explicit `@commit_point` gating for destructive save/account mutations (`game.commit_destructive`)
- **Inline Skill Distillation**:
  - Compiles recorded trajectories into `VerifiedSkill` assets via `SkillCompiler`, enforces negative + positive `OutcomeVerifier` gates, persists to `SkillRegistry`, and exports MaaFramework pipeline JSON.

## Quick Start

```bash
# Run the zero-dependency offline showcase (conformance 6/6, reflex loop, fallback, Code Mode, MCP v2)
python -B -X utf8 packs/pack_game/examples/demo_game_pack.py
```

```python
from pathlib import Path
from patchwork_use.runtime.session import Session
from patchwork_use.spi.pack import load_domain_pack, run_pack_conformance

pack = load_domain_pack(Path("packs/pack_game"))
report = run_pack_conformance(pack)
assert report.ok  # 6/6 SPI conformance checks

with Session(domain="game", packs=[pack], profile="fast", dry_run=False) as sess:
    env = sess.recipe(
        "game.execute_journey",
        {
            "journey": {
                "journey_id": "daily_quest",
                "title": "Daily Quest Flow",
                "steps": [
                    {"step_id": "lobby", "action": "run_task", "params": {"task_name": "enter_lobby"}},
                    {"step_id": "quest", "action": "run_task", "params": {"task_name": "complete_quest"}},
                ],
                "expected_mutated_tables": ["quests", "wallet"],
                "verify_cold_restart": True,
                "distill_skill_id": "daily_quest_v1",
            }
        },
    )
    print(env.data["result"]["ok"])
```

## Pack Surface

| Category | Names |
|---|---|
| **Capabilities (10)** | `game.run_task`, `game.stop_task`, `game.click_target`, `game.send_key`, `game.input_sequence`, `game.wait_state`, `game.reflex_run`, `game.observe_telemetry`, `game.distill_skill`, `game.commit_destructive` |
| **Observers (4 scopes)** | `game.window`, `game.state` (+ secondary `game_visual_cv`), `game.telemetry`, `game.visual` |
| **Verifiers (5)** | `game.telemetry_clean`, `game.state_mutated`, `game.cold_restart_persisted`, `game.no_visual_telemetry_conflict`, `game.architecture_compliant` |
| **Recipes (4)** | `game.dismiss_overlays`, `game.execute_journey`, `game.farming_loop`, `game.qa_wave` |

## Cross-Platform Hygiene

All optional OS and runtime libraries (`maafw`, `mss`, `cv2`, `rapidocr`, `ctypes.WinDLL`) are imported lazily so `patchwork-pack-game` imports cleanly and passes its full offline test suite on both Windows and Linux CI.
