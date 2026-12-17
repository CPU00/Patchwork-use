# Patchwork-Use Service Provider Interface (SPI) Guide

`Patchwork-Use v0.1.4` formalizes a **composable middle-layer execution runtime** between upper AI agents and downstream actuators. Integrators can expose domain-specific applications, CLI tools, browser contexts, creative suites, or cross-language daemons through `patchwork_use.spi` without modifying Patchwork-Use core—while automatically inheriting Gate 0 security policies, multi-resource cross-process leases, crash-resume reconciliation, and multimodal video verification.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the internal middle-layer pipeline and [ADAPTERS.md](ADAPTERS.md) for vertical adapter recipes (`Win32DesktopAdapter`, `PlaywrightAdapter`, `MaaFrameworkAdapter`, `HttpRpcAdapter`, `CapabilityRegistry`).

---

## 1. The 3-Layer Composable Ecosystem

```mermaid
flowchart TB
    subgraph UPPER["Upper Layer: AI Agents and Orchestrators (API)"]
        MCP["PatchworkMcpServer (11 Canonical MCP Tools)"]
        CLI["JSON CLI (patchwork-use task | skill | incident)"]
        SDK["PatchworkRuntime (8-Verb Python SDK)"]
    end

    subgraph MID["Patchwork-Use Middle Layer (Execution, Safety and Memory)"]
        GW["ActionGateway (8 Hard Gates + SecurityPolicyEngine + PerceptionConflictGuard)"]
        LEASE["CrossProcessLeaseStore (Multi-Resource SQLite WAL Leases)"]
        ENG["TaskEngine + OutcomeVerifier + 4-State execution_mode"]
        MEM["Multimodal Perception and Centered Delta-z Vector Memory"]
    end

    subgraph SPI["Lower Layer: Downstream Actuators and Observers (SPI)"]
        CAP["@capability (+ .verify / .reconcile) via runtime.register"]
        ADAPT["SkillAdapter and CapabilityRegistry (P0 to P6)"]
        MAN["PluginManifest (patchwork.plugin.json)"]
        OBS["TelemetryProvider / ReadOnlySqliteObserver via runtime.register_observer"]
        RPC["HttpRpcAdapter (HTTP / JSON-RPC Daemons)"]
    end

    MCP --> GW
    CLI --> GW
    SDK --> GW
    GW <--> LEASE
    GW <--> ENG
    ENG <--> MEM
    GW --> CAP
    GW --> ADAPT
    GW --> RPC
    MAN --> ADAPT
    MAN --> CAP
    OBS --> ENG
    OBS --> MEM
```

| Layer | Role | Primary Surface | What It Owns |
|---|---|---|---|
| **Upper AI Agents (API)** | Intent, planning, coding loops | 11-tool stdio MCP (`patchwork-use mcp`), JSON CLI, 8-verb `PatchworkRuntime` | Goal decomposition, prompt reasoning, reading incident bundles |
| **Patchwork-Use Middle Layer** | Safety, state, leasing, distillation | `ActionGateway`, `CrossProcessLeaseStore`, `TaskEngine`, `OutcomeVerifier`, `SkillCompiler` | Gate 0 `OS-Harm` firewall, conflict checks, WAL crash-resume, 4-state `execution_mode`, `$0` skill replay |
| **Downstream Actuators (SPI)** | Domain execution & read-only truth | `@capability`, `SkillAdapter`, `PluginManifest`, `TelemetryProvider`, `HttpRpcAdapter` | App-specific deterministic actions, postcondition checks, idempotent reconcilers, log/DB telemetry |

---

## 2. Declarative `@capability`, `.verify`, `.reconcile`, and Observers

Use `@capability(name, side_effect, resources, permissions)` from `patchwork_use.spi` to turn any Python function into a policy-checked, lease-locked, crash-reconcilable runtime capability—without writing a full `SkillAdapter` subclass:

```python
from pathlib import Path
from patchwork_use import PatchworkRuntime
from patchwork_use.spi import capability

@capability(
    name="photoshop.export_png",
    side_effect="external_write",
    resources=["photoshop.instance.1"],
    permissions=["fs:write_workspace"],
)
def export_png(params: dict) -> dict:
    out = Path(params["output_path"])
    out.write_bytes(b"PNG_DATA")
    return {"ok": True, "path": str(out)}

@export_png.verify
def verify_export(params: dict, result: dict) -> bool:
    return bool(result.get("ok")) and Path(params["output_path"]).is_file()

@export_png.reconcile
def reconcile_export(step, ctx) -> str:
    return "ALREADY_DONE" if Path(step.params["output_path"]).is_file() else "NOT_EXECUTED"

rt = PatchworkRuntime(db_path="./state/runtime.db", dry_run=False)
rt.register(export_png)
rt.register_observer(my_telemetry_observer)
```

### Decorator & Registration Contracts

- **`@capability(name, side_effect, resources, permissions)`**:
  - `name`: Canonical capability identifier (for example, `"photoshop.export_png"` or `"browser.export_csv"`).
  - `side_effect`: Policy classification (`"read_only"`, `"local_write"`, `"external_write"`, `"system_exec"`, or `"credential_access"`) enforced by Gate 0 `SecurityPolicyEngine` and `TaskEngine`.
  - `resources`: Sequence of exclusive cross-process resource keys locked before execution (for example, `["photoshop.instance.1"]` or `["desktop_input", "browser.context.1"]`).
  - `permissions`: Required permission scopes audited against active trust and policy rules before actuation.
- **`.verify(...)`**: Registers a post-execution verifier for the capability. When verification runs and passes, the resulting `execution_mode` is promoted from `"executed"` to `"verified"`; when it fails, silent false passes are blocked.
- **`.reconcile(...)`**: Registers a crash-resume `StepReconciler` for `external_write` steps. After an unexpected process kill during a `RUNNING` step, `TaskEngine` invokes the reconciler on restart and expects `"ALREADY_DONE"`, `"NOT_EXECUTED"`, or `"AMBIGUOUS"` so side effects never silently double-execute.
- **`runtime.register(...)`**: Binds `@capability` handlers (or custom adapters/capability packs) onto `PatchworkRuntime` so `execute`, `run_skill`, `TaskEngine`, and MCP tool calls resolve to them directly.
- **`runtime.register_observer(...)`**: Attaches a read-only `TelemetryProvider` (such as `ReadOnlySqliteObserver` with `?mode=ro` or a structured log tailer) onto `PatchworkRuntime` for post-action truth checks and 4-signal `patchwork.incident_bundle/v2` capture.

For non-Python actuators (Rust, Go, TypeScript/Node.js, C#, or C++ daemons), wrap the local endpoint with `HttpRpcAdapter` over `127.0.0.1` JSON-RPC (`adapter.list_skills`, `adapter.execute`, `adapter.stop`)—see [ADAPTERS.md](ADAPTERS.md) for the JSON-RPC bridge recipe.

---

## 3. Packaging & Discovery: `PluginManifest` (`patchwork.plugin.json`)

Third-party integrations can be packaged declaratively using a `patchwork.plugin.json` manifest backed by `PluginManifest`, `load_plugin_manifest`, and `discover_plugins` in `patchwork_use.spi`.

See the complete runnable reference plugin and manifest in [`examples/third_party_plugin_template/`](../examples/third_party_plugin_template/patchwork.plugin.json) (and run `python -B -X utf8 examples/third_party_plugin_template/plugin_demo.py`).

### Manifest & Loader Flow

- **`patchwork.plugin.json` (`PluginManifest`)**: Declares plugin identity (`name`, `version`, description), exported capability/adapter entrypoints, supported skill/capability declarations, required resource leases, and permission metadata in a machine-checkable JSON contract.
- **`load_plugin_manifest(path)`**: Reads and validates a `patchwork.plugin.json` file into a typed `PluginManifest` descriptor before any plugin code is activated.
- **`discover_plugins(search_paths)`**: Scans plugin directories for valid `patchwork.plugin.json` manifests so host runtimes and coding agents can enumerate and attach downstream actuator packs dynamically without editing Patchwork-Use source files.

---

## 4. Adapter Conformance Suite (`run_adapter_conformance`)

Before shipping or registering a third-party `SkillAdapter` or plugin adapter, validate it with `run_adapter_conformance(adapter)` from `patchwork_use.spi`. The suite enforces **6 deterministic behavioral checks**:

| # | Check Name | What It Verifies |
|---|---|---|
| 1 | `name_nonempty` | `adapter.name` is a non-empty identifier string for audit trails, lease ownership, and incident bundles. |
| 2 | `capabilities_and_skills_listed` | `adapter.capabilities()` and `adapter.list_skills()` expose well-formed lists consistent with `supports(...)`. |
| 3 | `idempotent_stop` | Repeated calls to `stop_skill()` / `stop_task()` complete cleanly without raising or deadlocking (safe `InputMutex` / `KillSwitchMonitor` preemption). |
| 4 | `dry_run_safe_execution` | `attach(dry_run=True)` and `run_skill(...)` simulate cleanly in dry-run mode without mutating real OS or external state. |
| 5 | `unknown_skill_error_propagation` | Invoking an unknown/unregistered skill returns or raises an explicit failure rather than silently succeeding (`ok=True`). |
| 6 | `gateway_block_honored` | Dispatching through `ActionGateway` respects Gate 0 security policies, lease blocks, deadline expiry, and dry-run fencing without side-channel bypasses. |

Run the template plugin conformance check locally at any time:

```bash
python -B -X utf8 examples/third_party_plugin_template/plugin_demo.py
```

---

## 5. Cross-Process Multi-Resource Leases (`ActionIntent.resources`)

Single-lock desktop mutexes force unrelated background tools to wait behind GUI cursor locks, while omitted `lease_id` calls previously risked bypassing cross-process exclusion. In `v0.1.4`, `CrossProcessLeaseStore` and `ActionGateway` enforce **cross-process multi-resource leases** driven by `ActionIntent.resources`:

- **Resource-Scoped Parallelism**: Each `ActionIntent` (or `@capability(..., resources=[...])`) specifies the resource keys it touches—for example:
  - `["desktop_input"]` for physical Win32 mouse/keyboard/foreground-window control,
  - `["photoshop.instance.1"]` for a specific creative application instance,
  - `["browser.context.1"]` for an isolated Playwright browser profile, or
  - `["desktop_input", "photoshop.instance.1"]` when an action spans both.
- **Disjoint Concurrency, Overlapping Exclusion**: Two MCP processes operating on `browser.context.1` and `photoshop.instance.1` can execute concurrently, while two processes targeting the same `resource_key` serialize atomically through SQLite WAL `BEGIN IMMEDIATE` epoch-fenced leases.
- **Automatic Ephemeral Lease Acquisition**: If a caller submits an `ActionIntent` without an explicit `lease_id`, `ActionGateway` automatically acquires (and releases) an ephemeral cross-process lease covering all requested `ActionIntent.resources` (defaulting to the gateway's `lease_resource_key`, e.g. `desktop_input`). Callers can no longer accidentally skip cross-process mutual exclusion by omitting `lease_id`.
- **Global Safety Preemption**: `KillSwitchMonitor` (`PRIORITY_HUMAN`) and emergency stop (`PRIORITY_EMERGENCY_STOP`) preempt lower-priority leases cleanly across resources.

---

## 6. Strict 4-State `execution_mode` Contract

Every action and skill invocation surfaces an explicit 4-state `execution_mode` so upper agents and CI pipelines never confuse dry-run simulation or unverified side effects with verified completion:

| `execution_mode` | Meaning | Side Effects Occurred? | Postcondition Verified? |
|---|---|---|---|
| `simulated` | Intercepted by Gate 7 `dry_run` (or dry-run adapter simulation) | **No** | N/A |
| `executed` | Actuator/capability ran live, without a passing post-action verifier | **Yes** | **No** |
| `verified` | Actuator/capability ran live AND passed `.verify(...)` / `OutcomeVerifier` checks | **Yes** | **Yes** |
| `blocked` | Rejected before execution by `ActionGateway` (policy, conflict, lease, deadline, budget, or `CAPABILITY_UNAVAILABLE`) | **No** | **No** |

---

## 7. The `CAPABILITY_UNAVAILABLE` Coding-Agent Extension Loop

When an agent invokes a skill or capability that is not registered in `CapabilityRegistry`, `PatchworkRuntime`, or any discovered `PluginManifest`, Patchwork-Use **fails closed** with `execution_mode="blocked"` and reason **`CAPABILITY_UNAVAILABLE`** instead of silently succeeding as a no-op or falling back to blind raw coordinates.

Coding agents (`Codex CLI`, `Gemini CLI`, `Claude Code`) can treat `CAPABILITY_UNAVAILABLE` as a structured self-extension signal:

1. **Detect Gap**: Receive `execution_mode="blocked"` + `CAPABILITY_UNAVAILABLE` identifying the missing capability/skill and required target context.
2. **Author SPI Binding**: Implement a `@capability(name, side_effect, resources, permissions)` function (with `.verify(...)` and `.reconcile(...)`), a `SkillAdapter`, or an `HttpRpcAdapter` bridge, optionally packaged with `patchwork.plugin.json`.
3. **Verify Conformance Offline**: Run `run_adapter_conformance(adapter)` (all 6 checks) and `dry_run=True` checks before enabling live execution.
4. **Register & Retry**: Register via `runtime.register(...)` (or `discover_plugins(...)`) and re-run the blocked step—turning a capability gap into a permanent, verified, auditable integration.
