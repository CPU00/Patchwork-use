# `pack-example` — Reference Domain Pack for Patchwork-Use

`pack-example` is a complete, runnable, zero-external-dependency reference Domain Pack that models a stateful creative canvas application (`StudioCanvasApp`). It demonstrates every contract in the Patchwork-Use Domain Pack SPI without requiring Photoshop, Blender, After Effects, or any third-party packages.

## Pack Anatomy

| File | Purpose |
| --- | --- |
| `patchwork.plugin.json` | Declarative `PluginManifest` listing capabilities, observations, verifiers, recipes, commit points, and `entry_point`. |
| `bridge.py` | `StudioCanvasApp` (stateful canvas, stdlib `zlib`+`struct` PNG writer, snapshot/undo stack) and `StudioBridge` (in-proc + loopback HTTP JSON-RPC 2.0 server & `HttpStudioBridgeClient` implementing `BridgeTransportProtocol`). |
| `observers.py` | Primary native semantic `@observer("studio.document")` and secondary visual/OCR `@observer("studio.document", name="studio_visual_ocr", primary=False)` for cross-source `EvidenceFusion`. |
| `capabilities.py` | P0 native capabilities (`studio.add_layer`, `studio.select_subject`, `studio.add_drop_shadow`, `studio.export`), P2 local CV fallback for `studio.select_subject`, and `@commit_point`-gated `studio.publish`. |
| `verifiers.py` | Domain `@verifier` predicates (`studio.layer_count_at_least`, `studio.export_png_valid`, `studio.no_visual_conflict`). |
| `recipes.py` | Parameterized `@recipe("studio.hero_export_bundle")` orchestrating select, drop shadow, multi-size PNG exports, and verification. |
| `pack.py` | `create_example_pack` / `create_example_bundle` factories assembling the `DomainPack`. |
| `fixtures/golden_cases.json` | Three golden evaluation cases (`true_pass_hero_export`, `false_pass_low_mask_coverage`, `visual_ocr_conflict_detected`). |
| `demo.py` | End-to-end runnable demo printing a structured JSON summary covering conformance, standalone calls, Code Mode, fast vs strict latency, commit points, rollback, fallback, conflict fusion, and MCP v2. |

## Running the Demo and Tests

From the repository root:

```bash
PYTHONPATH=src python -B -X utf8 examples/pack_example/demo.py
```

Or directly without `PYTHONPATH`:

```bash
python -B -X utf8 examples/pack_example/demo.py
```

Run the pack test suite:

```bash
python -B -X utf8 -m pytest -q -p no:cacheprovider tests/test_p0_pack_example.py
```

## Adapting This Template to Real Domain Packs

Replace `StudioCanvasApp` and `StudioBridge` with a resident bridge to your target application while keeping the SPI surface unchanged:

- **`pack-photoshop`**: Connect `bridge.py` to an Adobe UXP / ExtendScript loopback bridge; map `studio.select_subject`, `studio.add_drop_shadow`, and `studio.export` to DOM / BatchPlay calls, and back `SnapshotProviderProtocol` with Photoshop History States.
- **`pack-blender`**: Run the loopback HTTP JSON-RPC server inside a Blender Python (`bpy`) add-on timer; expose scene graph observers (`blender.scene`), P0 `bpy` operators, and `bpy.ops.ed.undo_push` / undo snapshots.
- **`pack-ae`**: Bridge to After Effects via CEP/ExtendScript queue; observe compositions, timelines, and render queue items; gate final renders/uploads with `@commit_point`.
- **`pack-tax`**: Wrap browser/ERP/filing APIs with semantic form observers + local OCR cross-check (`EvidenceFusion`) to catch silent UI mismatch, and gate final submission (`tax.submit_return`) as a mandatory `@commit_point` with `requires_report=True`.
- **`pack-game`**: Pair P0 memory/telemetry or structured UI observers with P2 local CV/OCR fallback channels in `ChannelRouter`, and express multi-step farming/combat loops as parameterized `@recipe` functions or Code Mode programs.
