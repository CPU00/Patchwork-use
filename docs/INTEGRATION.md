# Choose the smallest useful integration

Identify what the host lacks. Keep an existing file decoder, reliable API or live stream. A high-value integration may need just one capability. If direct tools already meet the requirements, skip setup.

| Need | Entry | What stays with the host |
|---|---|---|
| One local transformation | Direct component | Input fidelity and timing |
| Multiple observation sources | ChannelRouter with explicit read_only providers | Freshness requirements and cross-checks |
| Verified interaction | Session.act, optionally MCP v2 | Policy choice and reconciliation |
| Repeatable local logic | Recipe or Code Mode | Business rules, cancellation policy |
| Durable steps | TaskEngine | Process supervision, retention and restart decisions |

## Provider migration

Declare `side_effect="read_only"` on every genuinely read-only provider to enable TTL caching and automatic fallback. The default is a write. Providers for one capability must share an effect class. Split mixed registrations into distinct capabilities. Latency budgets reorder candidates before execution and do not enforce a deadline.

After a write starts, a timeout, low confidence or ambiguous failure ends this route with `WRITE_OUTCOME_UNKNOWN`. Read independent evidence before deciding on another attempt. A trusted handler may return `{"ok": False, "execution_status": "not_applied"}` only when it knows no mutation occurred, e.g. unsupported operation before dispatch. This permits fallback. The router cannot prevent retries outside this call or enforce exactly-once delivery.

## Local inventory

Reinstall after switching console entry points. `patchwork-use doctor --json` reports discovery of Pillow, the Game Pack and FFmpeg. A missing optional component does not block unrelated work. The command does not verify binary usability, credentials or cloud connectivity. Run `python -m patchwork_use.preflight` for the same inventory from source.

Use [component measurements](INTEGRATION-PROBE.md) to select a path. A Session may collect state or evidence. Inspect enabled adapters, leases and recorders before assuming a disk-free workflow.
