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

- **`dry_run_input=True` by Default**: All keyboard and mouse actuation is simulated and logged unless the operator explicitly opts in to live OS input.
- **8-Gate `ActionGateway` Narrow Waist + Gate 0 `SecurityPolicyEngine`**: Every side-effecting action—from `SkillAdapter`, `MacroRunner`, `PlaywrightAdapter`, `gemini-4-live`, CLI, or MCP—passes through a single choke point:
  - **Gate 0 (`SecurityPolicyEngine`)**: Code-enforced rules for workspace path confinement, sensitive credential/system path denylists, dangerous shell command denylists, untrusted-source taint blocking (`external_write`, `shell_exec`, `credential_access`), and prompt-injection sanitization.
  - **Gates 1–7 (Runtime Gates)**: Stale foreground window rejection, expired deadline check, revoked `ControlLease` check, cancelled thread check, mode lock (`MODE_HUMAN` / interaction mode), dry-run gate, and `BudgetController` / `CostGuard` USD circuit breakers.
- **`PerceptionConflictGuard`**: Compares structured accessibility/DOM state against live pixels/OCR and blocks blind actuation when visual discrepancies (such as unexpected modals or overlays) are detected.
- **`KillSwitchMonitor`**: Physical operator override—pressing **`Esc×2`** within 600 ms or moving the mouse beyond the safety threshold immediately transitions the Arbitrator to `MODE_HUMAN` and revokes synthetic input.
- **Read-Only Telemetry (`?mode=ro`)**: Database observers (such as `ReadOnlySqliteObserver`) open target SQLite files strictly in read-only URI mode (`file:...?mode=ro`), guaranteeing zero mutation of external application state.

---

## Scope & Boundary Notice (`CliAgentProvider`)

The opt-in `CliAgentProvider` integration (for delegating reasoning or recovery steps to external local CLI agents) is strictly intended for **low-frequency personal exploration and single-step drift self-healing**.

- It is **disabled by default** and never invoked without explicit user opt-in.
- Users who enable `CliAgentProvider` are solely responsible for complying with each external CLI vendor's Terms of Service (ToS), acceptable use policies, authentication rules, and rate limits.
- Patchwork-Use does not support or condone automated high-frequency scraping, ToS circumvention, or credential sharing across third-party CLI services.
