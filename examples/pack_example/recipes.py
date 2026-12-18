"""Parameterized domain recipes runnable inside Session.recipe() or Code Mode."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from patchwork_use.spi.pack import RecipeCallable, recipe


def build_recipes() -> list[RecipeCallable]:
    """Build the parameterized recipes shipped with ``pack-example``."""

    @recipe(
        "studio.hero_export_bundle",
        description="Select subject, apply drop shadow, export multi-size PNGs, and verify outputs.",
        params_schema={
            "type": "object",
            "properties": {
                "subject_layer": {"type": "string", "default": "layer_hero"},
                "sizes": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "default": [1080, 720, 360],
                },
                "output_dir": {"type": "string"},
            },
        },
    )
    def hero_export_bundle(pw: Any, params: dict[str, Any]) -> dict[str, Any]:
        subject_layer = params.get("subject_layer")
        raw_sizes = params.get("sizes")
        sizes = (
            [int(s) for s in raw_sizes]
            if isinstance(raw_sizes, (list, tuple)) and raw_sizes
            else [1080, 720, 360]
        )
        output_dir = str(params.get("output_dir") or "").strip()

        select_args: dict[str, Any] = {}
        if subject_layer:
            select_args["layer_id"] = str(subject_layer)
        sel = pw.act("studio.select_subject", select_args, expect={"mask.coverage": (">=", 0.5)})
        layer_id = str(sel["layer_id"])

        pw.act(
            "studio.add_drop_shadow",
            {"layer_id": layer_id, "radius": 14.0, "opacity": 0.65, "offset_x": 0, "offset_y": 8},
        )

        exported: list[dict[str, Any]] = []
        assertions: list[str] = [
            "studio.layer_count_at_least(min_count=2)",
            "studio.no_visual_conflict",
        ]
        for size in sizes:
            fname = f"hero_{size}x{size}.png"
            out_path = str(Path(output_dir) / fname) if output_dir else fname
            exp = pw.act(
                "studio.export",
                {
                    "path": out_path,
                    "width": size,
                    "height": size,
                    "layer_id": layer_id,
                },
            )
            resolved_path = str(exp["path"])
            exported.append({"size": size, "path": resolved_path})
            assertions.append(
                f"studio.export_png_valid(path={resolved_path!r}, min_width={size}, min_height={size})"
            )

        ver = pw.verify(assertions)
        return {
            "subject_layer": layer_id,
            "exported": exported,
            "verification": dict(ver),
        }

    return [hero_export_bundle]


__all__ = [
    "build_recipes",
]
