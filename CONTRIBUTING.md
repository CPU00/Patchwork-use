# Contributing to Patchwork-Use

Thank you for your interest in contributing to **Patchwork-Use**! We welcome bug reports, documentation improvements, new `ModelProvider` and `SkillAdapter` integrations, and reusable distilled skills for `skills_catalog/`.

All contributors are expected to follow our [Code of Conduct](CODE_OF_CONDUCT.md) and [Security Policy](SECURITY.md).

---

## Prerequisites

- **Python**: `3.12` or `3.13` (`requires-python = ">=3.12"`)
- **Package manager**: [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`
- **Optional system tools**: `ffmpeg` (only required for live Layer-0 video encoding; all unit tests and offline verification suites run without API keys or live capture)

---

## Local Development Setup

Fork and clone the repository:

```bash
git clone https://github.com/CPU00/Patchwork-Use.git
cd Patchwork-Use
```

Install in editable mode with development dependencies:

```bash
# Recommended: uv
uv venv
uv pip install -e ".[dev]"

# Or standard pip
python -m venv .venv
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

Optional feature extras can be installed as needed: `capture`, `desktop-win`, `maa`, `cv`, `browser`, `ocr` (for example, `pip install -e ".[dev,cv,browser]"`).

---

## Running Verification Locally

Run the full CI verification suite locally before opening a pull request (zero API keys and zero live OS input required):

```bash
# 1. Static type checking (must report 0 errors)
pyright src tests examples scripts

# 2. Unit and integration tests
python -B -X utf8 -m pytest -q -p no:cacheprovider

# 3. Documentation drift check
python -B -X utf8 scripts/check_docs_drift.py

# 4. Distilled skill catalog offline verification
python -B -X utf8 examples/distill_catalog_suite.py

# 5. MCP closed-loop live probe (offline stdio JSON-RPC 2.0)
python -B -X utf8 examples/mcp_closed_loop_live_probe.py
```

---

## Extension Guides

### 1. Adding a New `ModelProvider`

1. Implement the provider protocol under `src/patchwork_use/providers/` following existing adapters (Gemini, OpenAI-compatible, Anthropic).
2. Register capability routing metadata in `CapabilityRouter` with proper HTTP `429` cooldown handling, budget reporting via `BudgetController`, and strict non-retry on side-effecting calls.
3. Respect `local_only` privacy mode and Free-first → Paid fallback conventions.
4. Add offline unit tests under `tests/` using deterministic fakes/mocks—never require live network credentials in CI.

### 2. Adding a New `SkillAdapter` or `CapabilityAdapter`

1. Implement the adapter under `src/patchwork_use/adapters/` or `src/patchwork_use/capabilities/` and register its priority tier in `CapabilityRegistry` (`P0 API/CLI` through `P6 SendInput`).
2. Route **every** side-effecting action through `ActionGateway` (never bypass the gateway to call OS input APIs or subprocesses directly).
3. Support `dry_run_input=True` cleanly so every action can be simulated, logged, and tested without touching live OS input.
4. Update [docs/ADAPTERS.md](docs/ADAPTERS.md) and add tests covering both normal and policy-blocked paths.

### 3. Contributing a Distilled Skill to `skills_catalog/`

1. Follow the two-phase distillation pipeline (`Explore → Candidate → OutcomeVerifier → Verified → $0 Replay`).
2. Provide deterministic `OutcomeVerifier` postconditions so the skill's success is verified objectively rather than assumed.
3. Export both `<skill_id>.skill.json` and the MaaFramework Pipeline v2 `<skill_id>.maa.json`, along with its machine-readable provenance record in `skills_catalog/records/` and an entry in `skills_catalog/DISTILLATION-LOG.md`.
4. Verify offline replay and catalog integrity with `python -B -X utf8 examples/distill_catalog_suite.py`.
5. Keep bundled skills generic, parameterized, and free of personal paths or proprietary third-party assets.

---

## Core Safety Invariants

Every contribution must preserve Patchwork-Use's safety architecture:

- **`ActionGateway` Narrow Waist**: All actuation—whether initiated by `SkillAdapter`, `MacroRunner`, `PlaywrightAdapter`, `gemini-4-live`, CLI, or MCP—must pass through `ActionGateway` and its 8 hard gates (Gate 0 `SecurityPolicyEngine` + 7 runtime gates).
- **`OutcomeVerifier` Gate**: Candidate skills may not be promoted to `Verified` without passing deterministic `OutcomeVerifier` checks.
- **`dry_run_input=True` by Default**: Live OS keyboard/mouse actuation must remain strictly opt-in; tests and default configurations must never emit live OS input.
- **Read-Only Telemetry (`?mode=ro`)**: Observers reading external SQLite databases must open them in strict read-only URI mode.
- **Zero Secrets or Private Data**: Never commit API keys, `.env.local` files, tokens, private local paths, or proprietary datasets.

---

## Pull Request Checklist

Before submitting a PR:

- [ ] `pyright src tests examples scripts` passes with 0 errors
- [ ] `python -B -X utf8 -m pytest -q -p no:cacheprovider` passes
- [ ] `python -B -X utf8 scripts/check_docs_drift.py` passes
- [ ] Offline examples (`distill_catalog_suite.py`, `mcp_closed_loop_live_probe.py`) pass
- [ ] Zero secrets, credentials, or private local paths included
- [ ] `dry_run_input=True` default preserved
- [ ] Relevant documentation (`README.md`, `docs/`, `CHANGELOG.md`) updated if behavior or interfaces changed
