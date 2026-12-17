# RFC-001: Heterogeneous Actuation Fabric, Bidirectional MaaFramework Compatibility & Skill Distillation

> **Status**: Implemented in v0.1.0–v0.1.2 (Historical Design RFC — for current runtime specifications, see [docs/ARCHITECTURE.md](ARCHITECTURE.md)).
> **Scope**: Evolving `Patchwork-Use` Layer 5 from a flat `SkillAdapter` into a composable, multi-tier **Actuation Fabric** covering bidirectional `MaaFramework` compatibility (`adapters/maa_bridge.py`), zero-dependency template macros (`macros/`), 6-space geometry & 7-tier automatic coordinate resolution (`core/coords.py`, `core/grounding.py`), skill distillation (`core/distiller.py`), capability-negotiated Win32 `SendInput` HAL (`adapters/input_win32.py`), and Tier S1 browser automation (`adapters/playwright_adapter.py`).

---

## 1. Architectural Evolution: From "AI Clicking Pixels" to a Skill Distillation Compiler

In `v0.1.0`, `Patchwork-Use` solves the **brain side** of computer use with a 4-tier heterogeneous cloud stack (`gemini-decision-2` + `gemini-4-live` + `gemini-embedding-2` + `gemini-robotics-er-2-preview`), while Layer 5 (`SkillAdapter`) remains a thin execution boundary (`Win32DesktopAdapter`, `HttpRpcAdapter`).

Real-world desktop, browser, mobile, and 3D automation exposes a structural symmetry: **execution needs the exact same heterogeneous specialization as reasoning**.

| Approach | Latency | Cost / Click | Fragility |
|---|---:|---:|---|
| Pure VLM Agents (screenshot → click every step) | 2,000–5,000 ms | High (exhausts 20 RPD free grounding fast) | Fails on DPI, multi-monitor negative coords, DirectInput/RawInput, background windows |
| Pure RPA / Macro Engines (static template/UIA scripts) | 1–15 ms | `$0` | Hard-stalls on unexpected dialogs, A/B layouts, or minor UI redesigns |
| **Patchwork-Use `v0.2.0` Actuation Fabric** | **2–15 ms steady-state / ~2s novel recovery** | **`$0` steady-state** | **Self-healing**: AI explores once → distills into deterministic macro/anchor → escalates back to AI only when UI drifts |

### 1.1 Splitting Layer 5 into Four Composable Sub-Layers

```mermaid
flowchart TB
    BRAIN["Layers 1–4: Heterogeneous Cloud Brain<br/>Decision-2 · Live-4 · Embedding-2 · Robotics-ER-2"] --> ARB["PatchworkArbitrator (4-State FSM + InputMutex + CostGuard)"]

    subgraph L5["Layer 5: Heterogeneous Actuation Fabric"]
        direction TB
        L53["L5.3 Declarative Macro & Graph Engine<br/>PatchworkMacro (Zero-Dep) ⇄ MaaFramework Pipeline v2"]
        L52["L5.2 7-Tier Auto Coordinate Resolver<br/>Anchor Cache → UIA/DOM → CV Template/Feature → OCR → SoM → Coarse-to-Fine VLM"]
        L51["L5.1 Capture & Geometry Plane<br/>WGC/DXGI/PrintWindow/ADB/CDP + 6 Typed Coordinate Spaces"]
        L54["L5.4 Capability-Negotiated Synthetic Input HAL<br/>UIA Semantic · Modern SendInput · WM_* Background · VDD/Child-Session · External Driver"]
        DISTILL["Skill Distillation Compiler<br/>Verified VLM Click → Cropped Patch + Relative ROI + OCR/UIA Signature → Tier-0 Anchor / Maa JSON"]
    end

    ARB --> L53
    ARB --> L52
    L53 --> L52
    L51 --> L52
    L52 --> L54
    L54 --> VERIFY["Closed-Loop ActionVerifier<br/>Localized ROI MAD + Cursor Shape + Telemetry Hit"]
    VERIFY -->|Verified novel VLM hit| DISTILL
    DISTILL -->|Promote to $0 local rule| L52
    DISTILL -->|Export JSON/YAML node| L53
    VERIFY -->|Miss / Drift| ARB
```

### 1.2 The Skill Distillation Loop (Turning 20 RPD Free Grounding into Infinite RPA)

1. **Explore (First Encounter)**: The agent needs `"Export CSV"` on a never-seen UI. Tiers 0–4 miss; Tier 5 (`gemini-robotics-er-2-preview`) resolves `(x_norm, y_norm)`.
2. **Execute & Verify**: `InputDriver` performs the click; `ActionVerifier` confirms a real state change via **localized ROI MAD** (around the target, immune to animated backgrounds), cursor hover shape, or `TelemetryProvider` hit.
3. **Distill**: `SkillDistiller` automatically records:
   - Multi-scale cropped template patch around `(x, y)` (e.g. `48×48` / `96×48` PNG);
   - Relative ROI `(rx, ry, rw, rh)` in `WindowClientPx` normalized space;
   - Accompanying UIA automation ID / control name and/or local OCR text token;
   - Screen perceptual hash bucket (`screen_phash`) + aspect ratio.
4. **Zero-Cost Replay**: On every future run, Tier 0 (`LearnedAnchorCache`) or Tier 2 (`TemplateMatch` inside the narrow ROI) resolves `"Export CSV"` in **`<5 ms` at `$0` and `0` cloud API calls**.
5. **Self-Healing on UI Redesign**: If an application update moves or restyles the button, local template/OCR misses → automatically escalates back to Tier 5 (`Robotics-ER-2`) → verifies → overwrites the stale anchor with the updated signature.

---

## 2. Bidirectional `MaaFramework` Compatibility

[`MaaFramework`](https://github.com/MaaXYZ/MaaFramework) is the most mature open-source C++/Python cross-platform CV & controller runtime for desktop, mobile, browser, and gamepad automation. Rather than treating it as a one-way wrapper, `Patchwork-Use` should integrate with `MaaFramework` **bidirectionally**.

### 2.1 Direction A: `Patchwork-Use` Driving `MaaFramework` (`MaaFrameworkAdapter`)

A generic, domain-agnostic `patchwork_use.adapters.maa_bridge.MaaFrameworkAdapter` wraps `maa` Python bindings (strictly optional extra `[maa]`):

- **Unified Multi-Platform Controllers**:
  - `Win32Controller` (desktop apps), `AdbController` (Android/emulators), `BrowserController` (web pages), `LinuxController` / `WlRootsController` / `KWinController`, `PlayCoverController`, `GamepadController`.
- **Capture Method Selection (`MaaWin32ScreencapMethodEnum`)**:
  - Foreground preset: `DXGI_DesktopDup_Window | ScreenDC` (fastest for full-screen / hardware-accelerated surfaces).
  - Background preset: `FramePool | PrintWindow` (Windows 10 1903+ Windows.Graphics.Capture; supports background & pseudo-minimized windows without stealing focus).
- **Input Method Selection (`MaaWin32InputMethodEnum`)**:
  - `Seize` (foreground highest compatibility), `SendMessage` / `PostMessage` (background), `SendMessageWithCursorPos` / `PostMessageWithCursorPos` (brief cursor move + restore for apps checking `GetCursorPos()`), `SendMessageWithWindowPos` / `PostMessageWithWindowPos` (zero cursor steal).
- **Controller Options (`MaaCtrlOptionEnum`)**:
  - `ScreenshotTargetExpand` (aspect-ratio-preserving uniform scaling to a reference `(W, H)`), `MouseLockFollow` (TPS/3D cursor-locked windows), `BackgroundManagedKeys` (virtual-key whitelist routed through background guardian).
- **Task & Event Integration**:
  - `tasker.post_task(entry, pipeline_override)` for dynamic runtime overrides;
  - `EventSink` forwarding `Node.Recognition` / `Node.Action` / `Task.Failed` directly into `PatchworkArbitrator.handle_adapter_event()`.

### 2.2 Direction B: `Patchwork-Use` Embedded INSIDE `MaaFramework`

Because `MaaFramework` supports Python `CustomRecognition` and `CustomAction` callbacks (`Resource.register_custom_recognition` / `register_custom_action`), **any existing `MaaFramework` project can gain Patchwork's cloud multimodal intelligence without rewriting its pipeline**:

```python
# Conceptual interface in patchwork_use.adapters.maa_bridge
class PatchworkGroundingRecognition(CustomRecognition):
    """Fallback recognizer inside a MaaFramework DAG.
    Invokes GroundingCascade (SoM -> Robotics-ER-2 -> Local VLM) only when
    higher-priority TemplateMatch/OCR nodes in `next` did not hit.
    """
    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        params = json.loads(argv.custom_recognition_param or "{}")
        # argv.image is BGR numpy.ndarray; convert to RGB PIL.Image
        res = self.cascade.resolve(image=bgr_to_pil(argv.image), target_desc=params["target"])
        if not res.ok or res.x_norm is None or res.y_norm is None:
            return None
        box = norm1000_to_pixel_rect(res.x_norm, res.y_norm, argv.image.shape, size=params.get("box_px", 24))
        return CustomRecognition.AnalyzeResult(box=box, detail={"tier": res.tier, "latency_ms": res.latency_ms})
```

Three drop-in `MaaFramework` extensions:
1. **`PatchworkGroundingRecognition`** (`CustomRecognition`): Semantic VLM click localization inside any Maa JSON node (`"recognition": "Custom"`).
2. **`PatchworkDecisionRecognition`** (`CustomRecognition`): Calls `gemini-decision-2` typed `noul`/`choice` questions to branch a Maa pipeline based on high-level visual state.
3. **`PatchworkLiveEscapeAction`** (`CustomAction`): Attached to a Maa node's `on_error` list; pauses the deterministic task, hands bounded control (e.g., `max_steps=8`) to `gemini-4-live` to clear an unknown popup or recover navigation, then returns `True` to resume the Maa DAG.

### 2.3 Schema Interoperability (`PatchworkMacro` ⇄ `MaaFramework` Pipeline v2)

| `PatchworkMacro` Concept | `MaaFramework` Pipeline v2 (`maa.pipeline`) | Notes |
|---|---|---|
| `match: direct` | `JDirectHit` | Unconditional pass-through node |
| `match: template` | `JTemplateMatch` (`template`, `roi`, `threshold`, `green_mask`) | Multi-scale NCC; `green_mask` ignores chroma-key regions |
| `match: feature` | `JFeatureMatch` (`detector="SIFT"`, `count`, `ratio`) | Scale & rotation invariant |
| `match: color` | `JColorMatch` (`lower`, `upper`, `method`, `connected`) | Fast state-indicator / health-bar / badge detection |
| `match: ocr` | `JOCR` (`expected`, `replace`, `only_rec`) | Regex/substring text match |
| `match: all / any` | `JRecognitionType.And` / `Or` | Composable boolean guards |
| `match: vlm_ground` | `Custom` → `PatchworkGroundingRecognition` | Cloud/local VLM fallback |
| `action: click / swipe / key / text / scroll` | `JClick`, `JSwipe`, `JClickKey`, `JInputText`, `JScroll` | Unified action semantics |
| `wait_freeze` | `wait_freezes` (`time`, `threshold`, `method`) | Frame-stability barrier replacing blind `sleep()` |

---

## 3. Zero-Dependency Template Macro Engine (`MacroGraph`)

Many desktop/browser users do not want to install C++ `MaaFramework` native binaries. `Patchwork-Use` should ship a lightweight pure-Python `patchwork_use.macros` engine (using only `numpy` + `Pillow` by default, with optional `opencv-python` / `rapidocr` / `winrt` accelerators):

### 3.1 Declarative Node Contract

```yaml
# Example: self-healing declarative macro graph
entry: open_export_dialog
interrupt:
  - dismiss_update_banner
  - dismiss_cookie_modal

nodes:
  open_export_dialog:
    recognize:
      any:
        - kind: uia
          name: "Export"
          control_type: "Button"
        - kind: template
          templates: ["assets/export_btn.png"]
          roi_norm: [750, 0, 1000, 150]
          threshold: 0.85
        - kind: ocr
          expected: ["Export", "导出"]
          roi_norm: [750, 0, 1000, 150]
    action:
      kind: click
      jitter: uniform_inset
    wait_freeze:
      duration_ms: 400
      mad_threshold: 1.2
    next: [confirm_csv_format]
    on_error: [escalate_to_live]
    timeout_ms: 8000
```

### 3.2 Key Design Principles
- **Recognizer Plug-Ins**:
  - `DirectHit`, `TemplateMatch` (pure-NumPy FFT/normalized cross-correlation fallback; OpenCV `TM_CCOEFF_NORMED` when installed, supporting transparent alpha masks), `FeatureMatch` (ORB/AKAZE via OpenCV), `ColorMatch` (RGB/HSV pixel ratio), `OCR` (pluggable: zero-install Windows 10/11 `Windows.Media.Ocr`, `RapidOCR`, or `Tesseract`), `UIAQuery`, `LogicalAnd`/`Or`, and `VLMDecision` (`gemini-decision-2` typed check).
- **`interrupt` Priority Lane**: Evaluated before `next` transitions so unexpected banners, toast confirmations, or session-timeout modals are cleared deterministically without derailing the main workflow.
- **`WaitFreeze` Stability Barrier**: Waits until consecutive frames stay below `mad_threshold` for `duration_ms` (capped by `timeout_ms`), eliminating flaky hardcoded `time.sleep()` delays across fast and slow machines.
- **Seamless Escalation**: Any node hitting `timeout_ms` or `on_error` emits a structured `AdapterEvent(kind="on_error")` into `PatchworkArbitrator`, automatically switching `MODE_SKILL → MODE_LIVE` (or `MODE_REPAIR`).

---

## 4. Automatic Coordinate Resolution & Geometry Engine

In production GUI agents, **coordinate-space mismatch** causes more failures than model hallucination. A 125% DPI scale, a second monitor positioned to the left (`x < 0`), a 7-pixel Win11 invisible DWM window shadow, or a 16:9 letterboxed viewport on a 21:9 monitor will silently shift every click off target.

### 4.1 Six Explicit Typed Coordinate Spaces (`core/coords.py`)

Never pass untyped `(x, y)` tuples across module boundaries. Define explicit value types and a single `CoordTransform` pipeline:

1. **`VirtualDesktopPx(x, y)`**: Signed physical screen coordinates across all monitors (`SM_XVIRTUALSCREEN` / `SM_YVIRTUALSCREEN` may be negative).
2. **`MonitorLocalPx(monitor_id, x, y, dpi_scale)`**: Physical pixels relative to a single monitor with PerMonitorV2 DPI awareness (`SetProcessDpiAwarenessContext(-4)`).
3. **`WindowClientPx(hwnd, x, y, width, height)`**: Client area strictly via `GetClientRect` + `ClientToScreen` (and `DwmGetWindowAttribute(DWMWA_EXTENDED_FRAME_BOUNDS)` for outer bounds — **never** raw `GetWindowRect`, which includes invisible Win10/11 drop-shadow margins).
4. **`ContentViewportPx(x, y, content_rect)`**: Active rendered content sub-rectangle after stripping black letterbox/pillarbox bars (or matching `ScreenshotTargetExpand` aspect scaling).
5. **`Normalized1000(x_norm, y_norm)`**: Canonical `0..1000` model/adapter space. Strict boundary adapters convert `Robotics-ER-2`'s `[y, x]` output into `(x_norm, y_norm)` in **one single place** so axis swaps are structurally impossible.
6. **`RelativeAnchor(anchor_id, dx_pct, dy_pct)`**: Resolution-independent offset relative to a matched UIA/OCR/template bounding box (e.g., `"input box 120% to the right of 'Username' label"`).

### 4.2 Seven-Tier Auto-Resolution Cascade (`AutoCoordinateResolver`)

Ordered strictly by **latency, determinism, and API cost**:

| Tier | Resolver | Latency | Cost | Best For |
|---|---|---:|---:|---|
| **Tier 0** | `LearnedAnchorCache` (distilled `(screen_phash, target)` + local patch verify) | `<2 ms` | `$0` | Previously grounded UI elements |
| **Tier 1** | Native Semantic Tree (Windows UIA / macOS AX / Browser DOM) | `2–10 ms` | `$0` | Standard desktop apps, Office, Electron, web pages |
| **Tier 2** | CV Template / Feature / Color Match (with ROI prior) | `3–15 ms` | `$0` | Custom-rendered icons, canvas toolbars, 3D HUDs |
| **Tier 3** | Local OCR + Spatial Relation (`right_of`, `below`, `inside`) | `15–45 ms` | `$0` | Dynamic text buttons, table rows, form labels |
| **Tier 4** | Set-of-Mark (`SoM`) Box Lookup (`som_id` / label) | `0 ms` | `$0` | Pre-annotated frames from UIA/OCR/CV proposals |
| **Tier 5** | **Coarse-to-Fine Cloud Grounding (`gemini-robotics-er-2-preview`)** | `1.8–3.0 s` | Free 20 RPD → Paid | Novel/unseen icons, ambiguous layouts |
| **Tier 6** | Local OpenAI-Compatible VLM (`Deixis` / `UI-TARS` / `Qwen2.5-VL`) → Direct | `0.5–2.5 s` | `$0` (local) | Offline / air-gapped environments |

#### Coarse-to-Fine ROI Zoom (Solving Sub-20px Small Icons)
On 1440p/4K displays, downsampling to 720p shrinks a `16×16` close icon to `~5 px`, causing `10–18 px` click error. When Tier 5 targets a small or dense control (or when Pass 1 click fails `ActionVerifier`), `AutoCoordinateResolver` automatically executes:
1. **Pass 1 (Coarse)**: Locate approximate `(x_norm, y_norm)` on the 720p frame.
2. **Pass 2 (Fine ROI Zoom)**: Crop a native-resolution `320×320` patch centered on Pass 1 directly from the original capture buffer (`crop_roi_hd`), re-ground inside the patch, and project back to `Normalized1000` — cutting error to **`<2 px`** without sending a full 4K frame.

### 4.3 Closed-Loop `ActionVerifier`
Full-frame MAD is easily fooled by animated wallpapers, video players, or blinking cursors. Upgrade `ActionVerifier` to combine:
1. **Localized ROI MAD**: Compare a `96×96` patch around the click coordinate `before` vs `after` (`150–300 ms`).
2. **Pre-Click Hover Signal (Optional)**: Check `GetCursorInfo()` (Win32) for pointer-to-hand / pointer-to-ibeam transition on hover before committing a destructive click.
3. **Telemetry Confirmation**: Cross-check `TelemetryProvider.check_action_hit()` (app logs / SQLite diff / DOM mutation).

---

## 5. Synthetic Input HAL & OS-Level Execution Boundaries

### 5.1 Why `v0.1.0`'s `mouse_event` / `keybd_event` Must Be Replaced

`Win32DesktopAdapter` in `v0.1.0` uses legacy `user32.mouse_event` and `user32.keybd_event`, which have 5 production defects:
1. **Broken multi-monitor / negative coordinates**: `SetCursorPos` + `mouse_event` breaks on negative-origin monitors and PerMonitorV2 mixed-DPI desktops.
2. **No hardware scancodes / extended flags**: DirectInput, SDL, and 3D engines often ignore virtual-key-only events without `KEYEVENTF_SCANCODE` and `KEYEVENTF_EXTENDEDKEY`.
3. **No Unicode text typing**: Cannot reliably type CJK, accented characters, or symbols across varying IME states.
4. **Unsafe modifier chords**: A crash or kill-switch mid-chord (`Ctrl+Shift+S`) can leave `Ctrl` physically stuck down in the OS input state.
5. **Foreground focus hijacking**: Always steals the user's cursor and foreground window.

### 5.2 Five-Tier Capability-Negotiated `InputDriver` Matrix

| Tier | Mechanism | Focus Steal | Background | Unicode / IME | Primary Use Case |
|---|---|---|---|---|---|
| **S1 · Semantic** | Windows UIA (`InvokePattern` / `ValuePattern`), Browser CDP (`locator.click` / `fill`) | **None** | **Yes** | Native UTF-8 | Native desktop apps, Electron, browsers |
| **S2 · Modern `SendInput`** | Win32 `SendInput` (`MOUSEEVENTF_ABSOLUTE \| MOUSEEVENTF_VIRTUALDESK`, `KEYEVENTF_SCANCODE \| KEYEVENTF_EXTENDEDKEY`, `KEYEVENTF_UNICODE`) | Yes | No | Native UTF-16 (`KEYEVENTF_UNICODE`) + atomic clipboard paste | Universal foreground Windows apps & 3D viewports |
| **S3 · Window Messages** | `SendMessage` / `PostMessage` (`WM_LBUTTONDOWN/UP`, `WM_CHAR`), plus `WithCursorPos` / `WithWindowPos` | None / Brief | **Yes** | `WM_CHAR` / `WM_UNICHAR` | Win32 message-loop apps when background execution is required |
| **S4 · Display / Session Isolation** | Parsec VDD virtual monitor (`stage_vdd`), Win32 Child Session / RDP-loopback, Linux Wayland `xdg-desktop-portal` + `uinput` | **Isolated** | **Yes (virtual desktop)** | Full | Unattended multi-hour runs without disturbing the user's physical desk |
| **S5 · External Controller Bridge** | `MaaControllerInputDriver` (Win32/ADB/Gamepad), `CDPInputDriver`, `ADBInputDriver` | Per backend | Per backend | Per backend | Cross-platform & domain-specific runtimes |

### 5.3 Hard Engineering Rules for `SendInput` (Tier S2)
- **Virtual-Desktop Normalization**: Map `(screen_x, screen_y)` using `SM_XVIRTUALSCREEN`, `SM_YVIRTUALSCREEN`, `SM_CXVIRTUALSCREEN`, `SM_CYVIRTUALSCREEN` into `0..65535` with `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE` — handles left/top negative monitors seamlessly.
- **Guaranteed Modifier Cleanup**: `KeyChord` (`["CTRL", "SHIFT", "S"]`) tracks every pressed modifier and releases all of them in reverse order inside a `finally` block (and on `KillSwitchMonitor` trigger).
- **Smooth Drag & Relative Camera Move**: Split drags into `N` cubic-Bezier micro-steps with `MOUSEEVENTF_MOVE_NOCOALESCE` (preventing Windows coalescing from teleporting drags); support relative `dx/dy` streams for 3D camera/CAD orbit.
- **Honest OS Security Boundaries**:
  - **UIPI (User Interface Privilege Isolation)**: A standard-privilege process cannot inject `SendInput` or `PostMessage` into an Administrator-elevated window; `InputDriver.preflight()` must detect privilege mismatch early and fail-closed with `ERR_UIPI_ELEVATION_MISMATCH`.
  - **Protected / Kernel-RawInput Surfaces**: Applications reading exclusively from kernel RawInput or protected UAC desktops will reject user-mode synthetic input. `Patchwork-Use` strictly stays in documented user-mode APIs and pluggable external controller interfaces — it **never** ships invasive kernel drivers or security-control bypasses.

---

## 6. Concrete `v0.2.0` Implementation Roadmap

| Wave | Target | Modules to Add / Upgrade | Verification Criteria |
|---|---|---|---|
| **Wave A (`v0.2.0-alpha`)** | Geometry, Modern Input & Skill Distillation | `core/coords.py` (6 typed spaces + `DWMWA_EXTENDED_FRAME_BOUNDS` + virtual desktop math)<br>`adapters/input_win32.py` (modern `SendInput` + `KEYEVENTF_UNICODE` + modifier-safe chords + Bezier drag + UIPI check)<br>`core/distiller.py` (`LearnedAnchorCache` + patch cropper + Maa JSON exporter)<br>Upgrade `core/grounding.py` (7-tier cascade + coarse-to-fine ROI zoom) | Unit tests for negative multi-monitor coords, DPI 100%–200%, axis-swap immunity, modifier cleanup on exception, anchor cache promotion & drift re-escalation; `pyright 0` |
| **Wave B (`v0.2.0-beta`)** | Bidirectional `MaaFramework` Bridge | `adapters/maa_bridge.py`: generic `MaaFrameworkAdapter` (`Win32`/`ADB`/`Browser`/`Linux`), `PatchworkGroundingRecognition`, `PatchworkDecisionRecognition`, `PatchworkLiveEscapeAction`, Pipeline v2 schema converter | Offline mock-binding tests for both directions + optional real `maafw` smoke test; zero hard dep when `[maa]` extra is not installed |
| **Wave C (`v0.2.0`)** | Zero-Dep Macro Engine & Semantic Providers | `macros/engine.py` (`MacroNode`, `MacroGraph`, `MacroRunner`, `interrupt`, `WaitFreeze`)<br>`macros/recognizers.py` (pure-NumPy/OpenCV `TemplateMatch`, `ColorMatch`, `Windows.Media.Ocr` / `RapidOCR`, Windows UIA)<br>`adapters/playwright_adapter.py` (Tier S1 browser semantic adapter) | End-to-end offline macro graph + `WaitFreeze` + `interrupt` popup test + synthetic escalation `MODE_SKILL → MODE_LIVE → distilled Tier-0 replay` |
