"""Domain verifiers for studio document state, PNG export validity, and visual-vs-native fusion."""

from __future__ import annotations

from typing import Any

from patchwork_use.kernel.world_model import WorldModel
from patchwork_use.runtime.evidence import EvidenceFusion
from patchwork_use.spi.pack import VerifierCallable, verifier

from .bridge import StudioBridge, inspect_png_header


def build_verifiers(bridge: StudioBridge) -> list[VerifierCallable]:
    """Build domain verifiers for ``ExpectationEvaluator`` and ``Session.verify``."""

    @verifier(
        "studio.layer_count_at_least",
        description="Verify that the active studio document has at least min_count layers.",
    )
    def verify_layer_count_at_least(ctx: dict[str, Any], min_count: int = 1) -> dict[str, Any]:
        wm = ctx.get("world_model")
        actual: int | None = None
        if isinstance(wm, WorldModel):
            found, val, _ent = wm.query("studio.document.layer_count")
            if found and isinstance(val, (int, float)):
                actual = int(val)
        if actual is None:
            doc = bridge.call("document.get")
            actual = int(doc.get("layer_count", 0))
        ok = actual >= int(min_count)
        return {
            "ok": ok,
            "actual": actual,
            "expected": int(min_count),
            "confidence": 1.0,
            "detail": "" if ok else f"layer_count {actual} < required {int(min_count)}",
        }

    @verifier(
        "studio.export_png_valid",
        description=(
            "Verify that an exported PNG file exists, has valid PNG magic + IHDR, and meets dimensions."
        ),
    )
    def verify_export_png_valid(
        ctx: dict[str, Any],
        path: str = "",
        min_width: int = 1,
        min_height: int = 1,
    ) -> dict[str, Any]:
        target_path = str(path or "").strip()
        if not target_path:
            action_res = ctx.get("action_result")
            if isinstance(action_res, dict):
                target_path = str(action_res.get("path", "")).strip()
        if not target_path:
            return {
                "ok": False,
                "actual": None,
                "expected": "valid_png_path",
                "confidence": 1.0,
                "detail": "MISSING_PNG_PATH",
            }
        header = inspect_png_header(target_path)
        w = int(header.get("width", 0))
        h = int(header.get("height", 0))
        ok = bool(header.get("valid")) and w >= int(min_width) and h >= int(min_height)
        detail = ""
        if not ok:
            detail = str(header.get("reason") or f"dimensions {w}x{h} < {min_width}x{min_height}")
        return {
            "ok": ok,
            "actual": header,
            "expected": {"valid": True, "min_width": int(min_width), "min_height": int(min_height)},
            "confidence": 1.0,
            "detail": detail,
        }

    @verifier(
        "studio.no_visual_conflict",
        description=(
            "Fuse native API and local visual/OCR observations to verify there is no cross-source conflict."
        ),
    )
    def verify_no_visual_conflict(
        ctx: dict[str, Any],
        attr: str = "layer_count",
        scope: str = "studio.document",
    ) -> dict[str, Any]:
        wm = ctx.get("world_model")
        if not isinstance(wm, WorldModel):
            return {
                "ok": False,
                "conflict": False,
                "confidence": 0.0,
                "detail": "WORLD_MODEL_UNAVAILABLE",
            }
        entities = wm.get_entities(scope)
        doc_id = bridge.app.doc_id
        if entities:
            doc_id = next(iter(entities.values())).entity_id
        fused = EvidenceFusion.fuse_world_attribute(wm, scope, doc_id, attr)
        conflict = bool(fused.get("conflict", False))
        ok = bool(fused.get("ok", False)) and not conflict
        return {
            "ok": ok,
            "conflict": conflict,
            "confidence": float(fused.get("confidence", 0.0)),
            "actual": fused,
            "expected": "no_visual_conflict",
            "detail": (
                f"EvidenceFusion conflict on {scope}:{doc_id}.{attr} (sources={fused.get('sources')})"
                if conflict
                else ""
            ),
        }

    return [
        verify_layer_count_at_least,
        verify_export_png_valid,
        verify_no_visual_conflict,
    ]


__all__ = [
    "build_verifiers",
]
