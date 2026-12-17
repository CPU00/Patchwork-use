# Security Policy

## Supported Versions

Security updates are applied to the current minor release line:

| Version | Supported |
| --- | --- |
| `0.1.x` | Supported |
| `< 0.1.0` | Unsupported |

---

## Reporting a Vulnerability

**Please do not report security vulnerabilities, exploit chains, or policy bypasses through public GitHub Issues or Discussions.**

Report vulnerabilities privately using GitHub Security Advisories:

- **Private Advisory**: <https://github.com/CPU00/Patchwork-Use/security/advisories/new>

When reporting, please include:

1. Affected version/commit and component (e.g. `ActionGateway`, `SecurityPolicyEngine`, `PatchworkMcpServer`, `CliCapabilityAdapter`).
2. Minimal reproduction steps or proof-of-concept (tested under `dry_run_input=True` wherever possible).
3. Impact assessment (e.g. workspace escape, policy bypass, untrusted-taint escalation, credential exposure).
4. Any suggested remediation or patch if you have one.

We aim to acknowledge private reports within **3 business days** and coordinate a fix and disclosure timeline with you before any public advisory is published.

---

## Built-In Runtime Safety Controls

Patchwork-Use enforces defense-in-depth at the runtime layer to prevent unintended OS actuation, credential leakage, or runaway execution:

- **`dry_run_input=True` / `dry_run=True` by Default (Zero-Side-Effect Isolation)**: All keyboard/mouse actuation and built-in `write_artifact` steps are simulated and logged unless the operator explicitly opts in to live execution (`--allow-live-input` / `dry_run=False`). Caller-supplied `allow_in_dry_run` parameters are ignored; dry-run file writes occur only when the server explicitly configures `dry_run_artifacts_root` (enforced with path traversal checks).
- **8-Gate `ActionGateway` Narrow Waist + Gate 0 `SecurityPolicyEngine`**: Every side-effecting action—from `SkillAdapter`, `MacroRunner`, `PlaywrightAdapter`, `gemini-4-live`, CLI, or MCP—passes through a single choke point:
  - **Gate 0 (`SecurityPolicyEngine` + `core/intent_factory.py`)**: Server-enforced trust ceilings (external callers such as MCP cannot self-declare `system` and automatically downgrade on untrusted `context_texts`), capability-derived minimum `side_effect` floors (callers can only escalate), single-use intent-bound HMAC-SHA256 approval tokens, NFKC/zero-width normalization for dangerous command & prompt-injection scanning, sensitive credential/system path denylists, and `allowed_write_roots` workspace write jails. In CLI/MCP (`patchwork-use mcp`, `patchwork-use task`), `allowed_write_roots` defaults to `<db_dir>/artifacts` (or `PATCHWORK_HOME/artifacts`) and can be expanded only via server-side `--write-root` flags or `PolicyRuleConfig`.
  - **Gates 1–7 (Runtime Gates)**: Cancellation check, cross-process emergency stop / human lock (`CrossProcessLeaseStore` `GLOBAL_ESTOP_KEY = "__global__"`), `CostGuard` USD budget check (`BUDGET_EXCEEDED` when `cost_guard` is attached), cross-process multi-resource & in-process `ControlLease` validation (`desktop_input` lease mandatory for all non-observation OS input regardless of declared `side_effect`), deadline freshness check, stale foreground window & world revision check, and the `dry_run` isolation gate.
- **OS Sandbox Guidance for Live GUI Typing**: Parameter-level path confinement cannot inspect free-form text typed by live GUI actuation (`computer.type_text`) into native OS **Save As** or file-picker dialogs. Whenever `--allow-live-input` is enabled for desktop automation, run inside an OS-level sandbox (dedicated non-privileged user account, Windows Sandbox, container, or isolated VDD session).
- **`PerceptionConflictGuard`**: Compares structured accessibility/DOM state against live pixels/OCR and blocks blind actuation when visual discrepancies (such as unexpected modals or overlays) are detected.
- **`KillSwitchMonitor` & `KillSwitchPoller`**: Live CLI/MCP sessions (`--allow-live-input`) start `KillSwitchPoller`, which actively polls Win32 `GetAsyncKeyState(0x1B)` (**`Esc×2`** within 600 ms), the `STOP` sentinel file (`PATCHWORK_HOME/STOP`), and `GetCursorPos` physical mouse delta (`> 80 px`) when `execution_mode="human_present"`. In the default `execution_mode="unattended_vdd"`, physical mouse movement is intentionally ignored to prevent false triggers from virtual-display cursor resets or RDP reconnects while `Esc×2` and `STOP` remain active; on non-Windows/headless hosts `KillSwitchPoller` monitors the `STOP` sentinel while host integrations can feed input hooks directly into `KillSwitchMonitor`. Triggering calls `force_human_takeover` on both `LeaseManager` and `CrossProcessLeaseStore`.
- **`CostGuard` & Paid Fallback Controls**: `ActionGateway` enforces `CostGuard.check_budget()` when `cost_guard` is attached, while cloud LLM/embedding/decision/grounding paths enforce `CostGuard` / `BudgetController` limits (default `$2.00/session`, `$10.00/day` on tracked token usage). Free→Paid automatic fallback triggers **only** on HTTP `429` / quota / rate-limit / transient / free-tier-unavailable errors (`is_quota_or_transient_error`), never on `400`/`401`/`404` client errors.
- **Read-Only Telemetry (`?mode=ro`)**: Database observers (such as `ReadOnlySqliteObserver`) open target SQLite files strictly in read-only URI mode (`file:...?mode=ro`), guaranteeing zero mutation of external application state.

---

## Scope & Boundary Notice (`CliAgentProvider`)

The opt-in `CliAgentProvider` integration (for delegating reasoning or recovery steps to external local CLI agents) is strictly intended for **low-frequency personal exploration and single-step drift self-healing**.

- It is **disabled by default** and never invoked without explicit user opt-in.
- Users who enable `CliAgentProvider` are solely responsible for complying with each external CLI vendor's Terms of Service (ToS), acceptable use policies, authentication rules, and rate limits.
- Patchwork-Use does not support or condone automated high-frequency scraping, ToS circumvention, or credential sharing across third-party CLI services.
