"""Typed domain observers feeding Patchwork-Use WorldModel (native API + visual OCR)."""

from __future__ import annotations

from patchwork_use.kernel.types import StateEntity
from patchwork_use.spi.pack import ObserverCallable, observer

from .bridge import StudioBridge


def build_observers(bridge: StudioBridge) -> list[ObserverCallable]:
    """Build the native primary observer and secondary visual/OCR observer for ``studio.document``."""

    @observer(
        "studio.document",
        detail="semantic",
        source="native_api",
        reliability=1.0,
        primary=True,
        description="Native API semantic state of the active studio canvas document.",
    )
    def observe_studio_document() -> list[StateEntity]:
        doc = bridge.call("document.get")
        doc_id = str(doc.get("doc_id", "doc_hero_01"))
        return [
            StateEntity(
                scope="studio.document",
                entity_id=doc_id,
                kind="document",
                attributes={
                    "doc_id": doc_id,
                    "width": int(doc.get("width", 0)),
                    "height": int(doc.get("height", 0)),
                    "active_layer": doc.get("active_layer"),
                    "active_layer_id": doc.get("active_layer_id"),
                    "layer_count": int(doc.get("layer_count", 0)),
                    "layers": list(doc.get("layers", [])),
                    "published_count": int(doc.get("published_count", 0)),
                },
                source="native_api",
                confidence=1.0,
            )
        ]

    @observer(
        "studio.document",
        name="studio_visual_ocr",
        detail="visual",
        source="local_ocr_cv",
        reliability=0.6,
        primary=False,
        description="Secondary local OCR/CV estimate of layer_count for cross-source conflict detection.",
    )
    def observe_studio_visual_ocr() -> list[StateEntity]:
        obs = bridge.call("document.visual_ocr")
        doc_id = str(obs.get("doc_id", "doc_hero_01"))
        return [
            StateEntity(
                scope="studio.document",
                entity_id=doc_id,
                kind="document",
                attributes={
                    "doc_id": doc_id,
                    "layer_count": int(obs.get("layer_count", 0)),
                },
                source="local_ocr_cv",
                confidence=0.6,
            )
        ]

    return [observe_studio_document, observe_studio_visual_ocr]


__all__ = [
    "build_observers",
]
