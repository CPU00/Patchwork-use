"""DomainPack factory assembling manifest, bridge, capabilities, observers, verifiers, and recipes."""

from __future__ import annotations

from pathlib import Path
import tempfile

from patchwork_use.spi.decorators import CapabilityCallable, CapabilitySpec
from patchwork_use.spi.manifest import load_plugin_manifest
from patchwork_use.spi.pack import (
    DomainPack,
    ObserverCallable,
    ObserverSpec,
    RecipeCallable,
    RecipeSpec,
    VerifierCallable,
    VerifierSpec,
)

from .bridge import StudioBridge, StudioCanvasApp
from .capabilities import build_capabilities
from .observers import build_observers
from .recipes import build_recipes
from .verifiers import build_verifiers

_PACK_DIR = Path(__file__).resolve().parent


def create_example_bundle(
    workspace_dir: Path | str | None = None,
    *,
    app: StudioCanvasApp | None = None,
) -> tuple[DomainPack, StudioBridge, Path]:
    """Create the reference ``DomainPack`` together with its ``StudioBridge`` and workspace directory."""
    if app is not None:
        ws = app.workspace_dir
        canvas_app = app
    else:
        ws = (
            Path(workspace_dir)
            if workspace_dir is not None
            else Path(tempfile.mkdtemp(prefix="patchwork_pack_example_"))
        )
        ws.mkdir(parents=True, exist_ok=True)
        canvas_app = StudioCanvasApp(workspace_dir=ws)

    bridge = StudioBridge(canvas_app)
    manifest = load_plugin_manifest(_PACK_DIR / "patchwork.plugin.json")
    capabilities: list[CapabilityCallable | CapabilitySpec] = list(build_capabilities(bridge))
    observers: list[ObserverCallable | ObserverSpec] = list(build_observers(bridge))
    verifiers: list[VerifierCallable | VerifierSpec] = list(build_verifiers(bridge))
    recipes: list[RecipeCallable | RecipeSpec] = list(build_recipes())
    pack = DomainPack(
        manifest=manifest,
        capabilities=capabilities,
        observers=observers,
        verifiers=verifiers,
        recipes=recipes,
        snapshot_provider=bridge,
        fixtures_path=_PACK_DIR / "fixtures" / "golden_cases.json",
        on_close=bridge.close,
    )
    return pack, bridge, ws


def create_example_pack(
    workspace_dir: Path | str | None = None,
    *,
    app: StudioCanvasApp | None = None,
) -> DomainPack:
    """Entry-point factory referenced by ``patchwork.plugin.json``."""
    pack, _bridge, _ws = create_example_bundle(workspace_dir=workspace_dir, app=app)
    return pack


__all__ = [
    "create_example_bundle",
    "create_example_pack",
]
