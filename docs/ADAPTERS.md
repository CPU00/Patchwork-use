# Patchwork-Use Adapter, Capability & Telemetry Plugin Guide

Patchwork-Use separates **what to observe and decide** (Layers 0–4 + `CapabilityRouter`) from **how to act on and inspect a target application** (the `ActionGateway` narrow waist + `CapabilityRegistry` + `SkillAdapter` + `TelemetryProvider`). To support a new desktop app, CLI tool, browser flow, mobile device, or custom automation daemon, plug into three clean interfaces:

- **`CapabilityRegistry` (`patchwork_use.capabilities`)** — priority-ordered capability routing from `P0 API/CLI` down to `P6 SendInput`, including built-in `CliCapabilityAdapter` (P0) and `DesktopUiaCapabilityAdapter` (P2).
- **`SkillAdapter` (`patchwork_use.adapters.base`)** — deterministic execution of actions and multi-step skills, mediated through `ActionGateway` + `ControlLease`.
- **`TelemetryProvider` (`patchwork_use.telemetry.base`)** — read-only structured signals (app logs, RPC/network traces, database diffs) aligned to each `TimeSlicePacket`.

---

## 1. Implementing a `SkillAdapter`

A `SkillAdapter` wraps deterministic actuation for a specific platform or domain. The Arbitrator guarantees via `InputMutex` that only one adapter holds the input token during `MODE_SKILL` (or during a temporary borrow from `MODE_LIVE`).

### Minimal Interface Contract

```python
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from patchwork_use.adapters.base import SkillAdapter, SkillResult


class MyCustomAdapter(SkillAdapter):
    """Example deterministic adapter for a vertical application."""

    name = "my_custom_adapter"

    def __init__(self, *, dry_run_input: bool = True) -> None:
        self.dry_run_input = dry_run_input
        self._stopped = True

    def list_skills(self) -> list[str]:
        return ["open_settings", "submit_form", "reset_view"]

    def execute(self, skill_name: str, params: dict[str, Any] | None = None) -> SkillResult:
        params = params or {}
        self._stopped = False
        try:
            if self.dry_run_input:
                return SkillResult(
                    ok=True,
                    skill_name=skill_name,
                    dry_run=True,
                    details={"simulated_params": params},
                )
            # Perform real deterministic actuation here
            return SkillResult(ok=True, skill_name=skill_name, dry_run=False)
        finally:
            self._stopped = True

    def stop(self) -> None:
        """Idempotent stop called by the Arbitrator before token handoff or KillSwitch."""
        self._stopped = True

    @property
    def is_stopped(self) -> bool:
        return self._stopped
```

> Always honor `dry_run_input=True` by default and make `stop()` idempotent and fast (<3s) so `KillSwitchMonitor` and `MODE_SKILL -> MODE_LIVE` handoffs never deadlock.

---

## 2. Vertical Domain Recipes

### A. Windows Desktop (`Win32DesktopAdapter` & `Win32SendInputDriver` — Win32 / UIA / SendInput HAL)

Use `Win32DesktopAdapter` (`adapters/win32_desktop.py`) together with the modern `Win32SendInputDriver` (`adapters/input_win32.py`) and 6-space `CoordTransform` (`core/coords.py`) for native Win32, WPF, Electron, or DirectX/Unity desktop windows:

- **DPI & Multi-Monitor Awareness**: Initialize `SetProcessDpiAwarenessContext(-4)` (`DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2`) and project through `CoordTransform` (`VirtualDesktopPx`, `MonitorLocalPx`, `WindowClientPx`, `ContentViewportPx`, `Normalized1000`, `RelativeAnchor`). `Win32SendInputDriver` normalizes negative multi-monitor coordinates via `MOUSEEVENTF_VIRTUALDESK`.
- **Modern Input Primitives**: Supports hardware scancodes, IME-immune UTF-16 `KEYEVENTF_UNICODE` typing (`type_unicode`), `finally`-protected modifier chords (`key_chord`), cubic Bezier drags (`drag_bezier`), UIPI elevation checks (`check_uipi_compatibility`), and Tier S3 background `PostMessageW`/`SendMessageW` clicks.
- **Skill Distillation (`core/distiller.py`)**: Verified VLM clicks can be promoted into `LearnedAnchorCache` for `$0` `<5 ms` local hits via `AutoCoordinateResolver` (`core/grounding.py`).
- **Dynamic Window Lookup**: Re-resolve the target `HWND` after app restarts or separate modal/SDK windows instead of caching a stale handle.

```python
from patchwork_use import CoordTransform, VirtualDesktopBounds, Win32DesktopAdapter, Win32SendInputDriver

adapter = Win32DesktopAdapter(dry_run=True)
adapter.attach(dry_run=True)

bounds = VirtualDesktopBounds(left=-1920, top=0, width=3840, height=1080)
driver = Win32SendInputDriver(dry_run=True, virtual_bounds=bounds)
driver.key_chord(["ctrl", "s"])
driver.type_unicode("Hello 世界 ✓")
```

### B. External CV / Macro Daemons (`HttpRpcAdapter`)

If you already have an external OpenCV template runner, macro engine, or language-specific automation daemon running locally, bridge it with `HttpRpcAdapter` over HTTP JSON-RPC (`127.0.0.1`):

```python
from patchwork_use.adapters.http_rpc import HttpRpcAdapter

rpc_adapter = HttpRpcAdapter(
    endpoint="http://127.0.0.1:8765/rpc",
    timeout_s=30.0,
    dry_run_input=True,
)
result = rpc_adapter.execute("run_macro", {"pipeline": "daily_smoke_test"})
```

Recommended JSON-RPC methods on the daemon side:
- `adapter.list_skills` → returns available deterministic pipelines/macros.
- `adapter.execute` → runs a named skill with parameters and returns `{ok, elapsed_ms, details}`.
- `adapter.stop` → immediately halts the active task and releases foreground window control.

### C. Browser Automation (`PlaywrightAdapter` — Tier S1 Playwright / CDP)

Use the built-in `PlaywrightAdapter` (`adapters/playwright_adapter.py`, optional extra `pip install -e ".[browser]"`) for web applications. Deterministic DOM clicks, form fills, and Set-of-Mark extraction cost **0 Layer 4 grounding calls** and work offline in `dry_run=True` mode without Playwright installed:

```python
from patchwork_use import PlaywrightAdapter, PlaywrightConfig

pw = PlaywrightAdapter(PlaywrightConfig(cdp_url="http://127.0.0.1:9222", dry_run=True))
pw.attach(dry_run=True)
frame = pw.grab_frame_som()
pw.run_skill("click_selector", {"selector": "button[type=submit]"})
```

Pair `PlaywrightAdapter` with Layer 1B (`gemini-decision-2` video QA) to catch visual layout regressions, canvas glitches, and transient toasts that DOM assertions miss.

### D. Bidirectional `MaaFramework` Bridge (`adapters/maa_bridge.py`)

Use `MaaFrameworkAdapter` (optional extra `pip install -e ".[maa]"`) to drive Win32, ADB, Browser, Linux, Gamepad, or PlayCover controllers through MaaFramework, or embed Patchwork's cloud multimodal intelligence directly inside an existing MaaFramework pipeline via `PatchworkGroundingRecognition`, `PatchworkDecisionRecognition`, `PatchworkLiveEscapeAction`, and `register_patchwork_extensions`. Use `PipelineSchemaConverter` to convert bidirectionally between Patchwork macro graphs and MaaFramework Pipeline v2 JSON.

### E. Zero-Dependency `MacroGraph` Engine (`macros/`)

For deterministic local workflows without installing external CV runtimes, build declarative DAGs with `MacroGraph`, `MacroNode`, `WaitFreezeSpec`, `MacroRunner`, and `MacroSkillAdapter` (`patchwork_use.macros`). Supports `interrupt` popup preemption, frame-stability barriers (`WaitFreezeSpec`), and composable recognizers (`DirectHitRecognizer`, `TemplateMatchRecognizer`, `FeatureMatchRecognizer`, `ColorMatchRecognizer`, `OcrRecognizer`, `UiaRecognizer`, `VlmDecisionRecognizer`, `LogicalAndRecognizer`, `LogicalOrRecognizer`).

### F. Mobile Automation (ADB)

For Android devices or emulators, either use `MaaFrameworkAdapter(MaaBridgeConfig(controller_kind="adb", ...))` or implement a lightweight `SkillAdapter` using `adb shell input tap`, `adb shell input swipe`, `adb shell input keyevent`, and `uiautomator dump`. Combine it with `scrcpy` or `adb exec-out screencap` feeding Layer 0 so the entire 4-tier cloud stack works identically on mobile apps.

### G. Priority-Ordered Capability Packs (`capabilities/` — `v0.1.2`)

Instead of jumping straight to pixel clicks, register your adapters in `CapabilityRegistry` so Patchwork-Use always prefers the most deterministic tier first:

| Tier | Constant | Built-In / Recommended Provider |
|---|---|---|
| **P0** | `TIER_P0_API_CLI` | `CliCapabilityAdapter` (allowlisted subprocess commands, `$0`, zero GUI fragility) |
| **P1** | `TIER_P1_BROWSER` | `PlaywrightAdapter` (semantic DOM / CDP selectors) |
| **P2** | `TIER_P2_UIA` | `DesktopUiaCapabilityAdapter` (Windows UIA tree + clipboard) |
| **P3** | `TIER_P3_VERIFIED_SKILL` | `SkillExecutor` / `SkillRegistry` ([`skills_catalog/`](../skills_catalog/README.md)) & `MacroSkillAdapter` |
| **P4** | `TIER_P4_CV_OCR` | `MaaFrameworkAdapter` / `TemplateMatchRecognizer` / `OcrRecognizer` |
| **P5** | `TIER_P5_VLM` | `RoboticsER2Client` / `CapabilityRouter` (novel UI only) |
| **P6** | `TIER_P6_RAW_INPUT` | `Win32SendInputDriver` (last-resort raw coordinates) |

```python
from patchwork_use import (
    CapabilityRegistry,
    CliCapabilityAdapter,
    DesktopUiaCapabilityAdapter,
    TIER_P0_API_CLI,
    TIER_P2_UIA,
)

registry = CapabilityRegistry()
registry.register(TIER_P0_API_CLI, "cli", CliCapabilityAdapter(dry_run=True), capabilities={"run_command", "read_file"})
registry.register(TIER_P2_UIA, "uia", DesktopUiaCapabilityAdapter(dry_run=True), capabilities={"click_uia", "read_clipboard"})
best = registry.resolve("run_command")  # Always picks P0 CLI over GUI tiers
```

---

## 3. Implementing a `TelemetryProvider`

A `TelemetryProvider` supplies time-sliced, read-only ground truth (`[t_start, t_end]`) to pair with Layer 0 video clips for four-signal root-cause triangulation.

### Minimal Interface Contract

```python
from __future__ import annotations

from typing import Any

from patchwork_use.telemetry.base import TelemetryProvider, TelemetrySlice


class AppLogTelemetryProvider(TelemetryProvider):
    """Tails an application log file and extracts lines within [t_start, t_end]."""

    name = "app_log_tail"

    def __init__(self, log_path: str) -> None:
        self.log_path = log_path
        self._offset = 0

    def snapshot_slice(self, t_start_s: float, t_end_s: float) -> TelemetrySlice:
        with open(self.log_path, "r", encoding="utf-8", errors="replace") as fh:
            fh.seek(self._offset)
            chunk = fh.read()
            self._offset = fh.tell()

        lines = [line for line in chunk.splitlines() if line.strip()]
        errors = [line for line in lines if "ERROR" in line or "Exception" in line]
        return TelemetrySlice(
            provider=self.name,
            t_start_s=t_start_s,
            t_end_s=t_end_s,
            events=lines,
            error_count=len(errors),
            summary={"error_lines": errors[:10]},
        )
```

### Read-Only SQLite Observer (`ReadOnlySqliteObserver`)

Use `ReadOnlySqliteObserver` to verify that UI actions actually persisted to the application's local or staging SQLite database—eliminating "False Pass" UI tests:

- Opens databases strictly with SQLite URI read-only mode: `sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)`.
- Supports `include_tables` allowlists and `ignore_tables` filters (use `ignore_tables` to exclude noisy heartbeat/metrics tables from row deltas).
- Computes before/after row counts and optional primary-key digests per `TimeSlicePacket`.

```python
from patchwork_use.telemetry.sqlite_observer import ReadOnlySqliteObserver

db_observer = ReadOnlySqliteObserver(
    db_path="./state/app.db",
    ignore_tables={"heartbeat_ticks", "session_metrics"},
)
baseline = db_observer.capture_snapshot()
# ... run SkillAdapter or live step ...
diff = db_observer.diff_since(baseline)
```

---

## 4. Registering Custom Plugins

See the runnable offline examples in `examples/custom_adapter_demo.py` and `examples/actuation_fabric_demo.py` to test your `SkillAdapter`, `TelemetryProvider`, and the full Layer-5 Actuation Fabric in `dry_run=True` mode without needing any API key:

```bash
python examples/custom_adapter_demo.py
python examples/actuation_fabric_demo.py
```
