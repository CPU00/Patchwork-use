# Patchwork-Use Roadmap

This document tracks shipped milestones and upcoming work for **Patchwork-Use**. Status labels distinguish verified/shipped engineering milestones from **Pending Execution** evaluation benchmarks.

---

## Shipped Milestones

| Version | Date | Focus | Observed Verification |
|---|---|---|---|
| **v0.1.0** | 2026-12-17 | 5-layer heterogeneous multimodal core, `CostGuard`, `KillSwitchMonitor`, 6-space `CoordTransform`, `LearnedAnchorCache`, Win32 `SendInput` HAL, MaaFramework bridge | Offline unit suite |
| **v0.1.1** | 2026-12-17 | Unified `ActionGateway` narrow waist, `ControlLease`, `WorldStateStore`, 7-scenario fault injection | Fault-injection suite |
| **v0.1.2** | 2026-12-17 | `EventStore` + `TaskEngine`, `BudgetController`, `SecurityPolicyEngine` (`OS-Harm` rules), `PerceptionConflictGuard`, 11-tool stdio MCP server, 8 catalog skills | Offline sandbox & CLI MCP probes |
| **v0.1.3** | 2026-12-17 | Multi-model L4 grounding ladder (`SoMGridGrounder`), `bind_default_task_handlers`, `CrossProcessLeaseStore`, `PatchworkRuntime` 8-verb SDK, `check_docs_drift.py` | Subprocess crash-resume E2E |
| **v0.1.4** | 2026-12-18 | Composable `@capability` SPI & `PluginManifest`, strict multi-resource leases, `intent_factory`, single-use HMAC tokens, `KillSwitchPoller`, centered `Δz` memory, local empirical pilot | `BENCHMARK-PILOT-v0.1.4.md` & `CASE-STUDY-GAME-ORACLE-LOOP.md` |
| **v0.1.5** | 2026-12-20 | Zero-dependency stdlib `kernel/`, `DomainPack` SPI, `ChannelRouter` write-safety (`WRITE_OUTCOME_UNKNOWN`), `CodeModeRunner`, `PatchworkMcpV2Server`, `pack_game` + `pack_game_sts2`, upgraded Layer 1/3 batch primitives | `1,270`-asset triage & `174`-question negative-control studies |
| **v0.1.6** | 2026-12-21 | Fail-closed target identity (`RESTRICTED_EXECUTABLE_STEMS`, `SENSITIVE_IDENTITY_MARKERS`), Step 5 `expected_pid`/`observation_epoch`/`metadata_complete`, `trace_id` propagation, `CoordinateSpace` + `PhysicalDpiScope`, bounded LRU `EscapeHatchPromotionTracker`, read-only `LoopbackStateSource` | **`433 passed, 3 ffmpeg-skipped`** (`tests/`, incl. `99/99` in `tests/test_p0_p1_cua_hardening.py`) + **`54 passed`** (`packs/pack_game/tests` + `packs/pack_game_sts2/tests`) = **`487 passed, 3 skipped`** |

---

## Upcoming Milestones

### v0.2.0 — Empirical Benchmark Execution & Live OS Soak (`Pending Execution`)
- **Full `PatchworkBench v1` Execution** ([`docs/BENCHMARK-DESIGN.md`](docs/BENCHMARK-DESIGN.md)):
  - Execute full Track 1 (`WAA-10` / desktop workflows), Track 2 (`DC-01..DC-04` live OS chaos), Track 3 (`OS-Harm-Policy`), and Track 4 (`ScreenSpot-Pro-100` / L4 grounding ladder) runs with live cloud/local VLM profiles.
- **Extended OS Soak & Multi-Platform Capture**:
  - Live Win32/VDD unattended soak testing for the 8 bundled `skills_catalog/` skills beyond deterministic offline sandbox verification.
  - PipeWire/Wayland and macOS capture parity alongside `PhysicalDpiScope` / `CoordinateSpace` provenance validation.
- **Skill Promotion Pipeline Automation**:
  - Optional interactive CLI/MCP workflow turning `EscapeHatchPromotionTracker` (`skill_promotion_hint`) candidates into reviewed `VerifiedSkill` drafts with explicit human confirmation.

### v0.2.x — Ecosystem & Domain Pack Expansion
- Additional read-only `LoopbackStateSource` and `DomainPack` templates for creative DCCs and browser/game debugging harnesses.
- Expanded `PatchworkMcpV2Server` / `CodeModeRunner` telemetry exports correlated by `trace_id`.
