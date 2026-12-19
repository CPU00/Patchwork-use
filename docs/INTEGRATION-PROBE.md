# Isolate integration costs

Run `python benchmarks/integration_probe.py` after installing the development dependencies. Save stdout as JSON. [Recorded Windows / Python 3.12 results](../benchmarks/integration_probe.json) and [source](../benchmarks/integration_probe.py).

Three fresh interpreters per module, bytecode writes disabled, elapsed import only. Median imports were 5.96 ms for the package, 21.8 ms for preflight, 66.46 ms for routing, 104.2 ms for Session and 398.07 ms for the full CLI. All ended with one Python thread and no audited writable open, mkdir or socket connect during import. Native operations, transient threads and actual workloads are outside this check.

Three rounds of 100 calls, one warmup each. Median of round medians in microseconds for the same constant read handler.

| Direct | Router | Session | MCP v2 in-process JSON | Code Mode single action |
|---:|---:|---:|---:|---:|
| 0.1 | 2.5 | 10.1 | 37.8 | 70.0 |

MCP includes JSON round trips without stdio or network. Code Mode includes program setup. Neither measures model latency or benefits of batching. Raw per-round p95 values are in the JSON.

## Controlled information loss

Move a single white square event through all 30 offsets against a black 640×360 frame. Direct frame access retained 30/30 positions. Sampling every sixth frame retained 5/30. A separate full-rate gate with an illustrative MAD threshold of 1 missed all 4×4 and 16×16 events and retained all 64×64 and 128×128 events. This tests the helper and an explicit policy, not a production default or a reconstruction of the [original MP4 run](CASE-STUDY-NEGATIVE-CONTROL.md).

## Next host comparison (pending)

Randomize five conditions within each host and repeat each on fresh sessions. A hides tools, B offers optional tools, C mandates discovery, D mandates one preconfigured helper, E supplies a preconfigured workflow. Keep the file, rubric, model settings, worker allowance and wall budget fixed. Record the actual worker topology. Repeat C/D with fixed workers to separate strategy changes. Compare A/B for visibility, B/C for mandates, C/D for setup plus tool choice and D/E for composition. Log discovery, setup, planning, observation, execution, verification and recovery spans separately. Score blind against independent answers, flag ambiguous items, and report coverage, accuracy, time and cost per run. Questions in one run share decisions.
