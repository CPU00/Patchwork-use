"""Tiered studio domain capabilities (P0 native API + P2 local CV fallback + commit point)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from patchwork_use.kernel.artifacts import ArtifactStore
from patchwork_use.kernel.types import ChannelTier
from patchwork_use.spi.decorators import (
    CapabilityCallable,
    CapabilityContext,
    capability,
    commit_point,
)

from .bridge import StudioBridge


def build_capabilities(bridge: StudioBridge) -> list[CapabilityCallable]:
    """Build P0 native capabilities, P2 fallback channel, and gated commit point."""

    @capability(
        "studio.add_layer",
        side_effect="local_write",
        resources=("studio.document",),
        permissions=("studio.write",),
        tier=int(ChannelTier.P0_NATIVE_API),
        adapter_name="studio_native_api",
        reliability=0.99,
        description="Add a new layer to the active studio document and make it active.",
        params_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "default": "NewLayer"},
                "kind": {"type": "string", "default": "raster"},
                "visible": {"type": "boolean", "default": True},
                "opacity": {"type": "number", "default": 1.0},
                "mask_coverage": {"type": "number", "default": 1.0},
                "layer_id": {"type": "string"},
            },
        },
    )
    def add_layer(
        ctx: CapabilityContext,
        name: str = "NewLayer",
        kind: str = "raster",
        visible: bool = True,
        opacity: float = 1.0,
        mask_coverage: float = 1.0,
        layer_id: str | None = None,
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "id": layer_id or "layer_dry_run",
                "layer_id": layer_id or "layer_dry_run",
                "name": name,
            }
        return bridge.call(
            "layer.add",
            {
                "name": name,
                "kind": kind,
                "visible": visible,
                "opacity": opacity,
                "mask_coverage": mask_coverage,
                "layer_id": layer_id,
            },
        )

    @capability(
        "studio.select_subject",
        side_effect="local_write",
        resources=("studio.document",),
        permissions=("studio.write",),
        tier=int(ChannelTier.P0_NATIVE_API),
        adapter_name="studio_native_api",
        reliability=0.98,
        description="Select the foreground subject on a layer via native API and return mask coverage.",
        params_schema={
            "type": "object",
            "properties": {
                "layer_id": {"type": "string"},
            },
        },
    )
    def select_subject_native(
        ctx: CapabilityContext,
        layer_id: str | None = None,
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            target = layer_id or bridge.app.active_layer_id
            return {
                "ok": True,
                "dry_run": True,
                "id": target,
                "layer_id": target,
                "mask": {"coverage": 0.86},
                "confidence": 0.96,
            }
        return bridge.call("subject.select", {"layer_id": layer_id, "via_fallback": False})

    @capability(
        "studio.select_subject",
        side_effect="local_write",
        resources=("studio.document",),
        permissions=("studio.write",),
        tier=int(ChannelTier.P2_LOCAL_CV_OCR),
        adapter_name="studio_local_cv_fallback",
        reliability=0.78,
        description=(
            "Fallback local CV subject segmentation when native API is unavailable or low-confidence."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "layer_id": {"type": "string"},
            },
        },
    )
    def select_subject_cv_fallback(
        ctx: CapabilityContext,
        layer_id: str | None = None,
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            target = layer_id or bridge.app.active_layer_id
            return {
                "ok": True,
                "dry_run": True,
                "id": target,
                "layer_id": target,
                "mask": {"coverage": 0.82},
                "confidence": 0.78,
            }
        return bridge.call("subject.select", {"layer_id": layer_id, "via_fallback": True})

    @capability(
        "studio.add_drop_shadow",
        side_effect="local_write",
        resources=("studio.document",),
        permissions=("studio.write",),
        tier=int(ChannelTier.P0_NATIVE_API),
        adapter_name="studio_native_api",
        reliability=0.99,
        description="Attach a drop shadow effect to the specified or active layer.",
        params_schema={
            "type": "object",
            "properties": {
                "layer_id": {"type": "string"},
                "radius": {"type": "number", "default": 12.0},
                "opacity": {"type": "number", "default": 0.65},
                "offset_x": {"type": "integer", "default": 0},
                "offset_y": {"type": "integer", "default": 6},
            },
        },
    )
    def add_drop_shadow(
        ctx: CapabilityContext,
        layer_id: str | None = None,
        radius: float = 12.0,
        opacity: float = 0.65,
        offset_x: int = 0,
        offset_y: int = 6,
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            target = layer_id or bridge.app.active_layer_id
            return {
                "ok": True,
                "dry_run": True,
                "id": target,
                "layer_id": target,
                "effect": {
                    "type": "drop_shadow",
                    "radius": radius,
                    "opacity": opacity,
                    "offset_x": offset_x,
                    "offset_y": offset_y,
                },
            }
        return bridge.call(
            "effect.add_drop_shadow",
            {
                "layer_id": layer_id,
                "radius": radius,
                "opacity": opacity,
                "offset_x": offset_x,
                "offset_y": offset_y,
            },
        )

    @capability(
        "studio.export",
        side_effect="local_write",
        resources=("studio.document", "filesystem.workspace"),
        permissions=("studio.export",),
        tier=int(ChannelTier.P0_NATIVE_API),
        adapter_name="studio_native_api",
        reliability=0.99,
        description="Render the canvas to a valid PNG file in the workspace and register an artifact handle.",
        params_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "output_dir": {"type": "string"},
                "filename": {"type": "string"},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "layer_id": {"type": "string"},
            },
        },
    )
    def export_canvas(
        ctx: CapabilityContext,
        path: str | None = None,
        output_dir: str | None = None,
        filename: str | None = None,
        width: int | None = None,
        height: int | None = None,
        layer_id: str | None = None,
    ) -> dict[str, Any]:
        w = int(width if width is not None else bridge.app.width)
        h = int(height if height is not None else bridge.app.height)
        if ctx.runtime_dry_run:
            planned = str(path or filename or f"{bridge.app.doc_id}_{w}x{h}.png")
            return {
                "ok": True,
                "dry_run": True,
                "path": planned,
                "file": {"exists": False, "size_bytes": 0},
                "image": {"width": w, "height": h},
            }

        raw_res = bridge.call(
            "document.export",
            {
                "path": path,
                "output_dir": output_dir,
                "filename": filename,
                "width": w,
                "height": h,
                "layer_id": layer_id,
            },
        )
        if not raw_res.get("ok", False):
            return raw_res

        png_bytes = raw_res.pop("raw_bytes", None)
        out_path = str(raw_res.get("path", ""))
        if png_bytes is None and out_path:
            p = Path(out_path)
            if p.is_file():
                png_bytes = p.read_bytes()

        result: dict[str, Any] = {
            "ok": True,
            "path": out_path,
            "file": dict(raw_res.get("file", {})),
            "image": dict(raw_res.get("image", {"width": w, "height": h})),
        }
        store = ctx.world_state.get("artifact_store")
        if isinstance(store, ArtifactStore) and isinstance(png_bytes, (bytes, bytearray)):
            ref = store.put_bytes(
                bytes(png_bytes),
                media_type="image/png",
                summary=f"Exported PNG {w}x{h} ({Path(out_path).name})",
                metadata={"path": out_path, "width": w, "height": h},
            )
            result["artifact"] = ref.to_dict()
        return result

    @commit_point(reason="Publishes rendered asset externally", requires_report=True)
    @capability(
        "studio.publish",
        side_effect="external_write",
        resources=("studio.document",),
        permissions=("studio.publish",),
        tier=int(ChannelTier.P0_NATIVE_API),
        adapter_name="studio_native_api",
        reliability=0.99,
        description="Publish exported assets to an external channel (requires explicit commit confirmation).",
        params_schema={
            "type": "object",
            "properties": {
                "channel": {"type": "string", "default": "cdn"},
                "paths": {"type": "array", "items": {"type": "string"}},
                "title": {"type": "string"},
            },
        },
    )
    def publish_assets(
        ctx: CapabilityContext,
        channel: str = "cdn",
        paths: list[str] | None = None,
        title: str = "",
    ) -> dict[str, Any]:
        if ctx.runtime_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "channel": channel,
                "paths": list(paths or []),
                "title": title,
            }
        return bridge.call(
            "document.publish",
            {
                "channel": channel,
                "paths": list(paths or []),
                "title": title,
            },
        )

    return [
        add_layer,
        select_subject_native,
        select_subject_cv_fallback,
        add_drop_shadow,
        export_canvas,
        publish_assets,
    ]


__all__ = [
    "build_capabilities",
]
