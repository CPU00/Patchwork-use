"""Formal Service Provider Interface (SPI) for third-party capabilities, manifests, domain packs, and conformance."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import attach_lazy

if TYPE_CHECKING:
    from .conformance import (
        AdapterConformanceReport,
        ConformanceCheck,
        run_adapter_conformance,
    )
    from .decorators import (
        CapabilityCallable,
        CapabilityContext,
        CapabilitySpec,
        ObserverHook,
        capability,
        commit_point,
        invoke_capability_handler,
        invoke_capability_verifier,
    )
    from .manifest import (
        PluginManifest,
        discover_plugins,
        load_plugin_manifest,
    )
    from .pack import (
        DomainPack,
        ObserverCallable,
        ObserverSpec,
        PackConformanceReport,
        RecipeCallable,
        RecipeSpec,
        VerifierCallable,
        VerifierSpec,
        load_domain_pack,
        observer,
        recipe,
        run_pack_conformance,
        verifier,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "AdapterConformanceReport": (".conformance", "AdapterConformanceReport"),
    "ConformanceCheck": (".conformance", "ConformanceCheck"),
    "run_adapter_conformance": (".conformance", "run_adapter_conformance"),
    "CapabilityCallable": (".decorators", "CapabilityCallable"),
    "CapabilityContext": (".decorators", "CapabilityContext"),
    "CapabilitySpec": (".decorators", "CapabilitySpec"),
    "ObserverHook": (".decorators", "ObserverHook"),
    "capability": (".decorators", "capability"),
    "commit_point": (".decorators", "commit_point"),
    "invoke_capability_handler": (".decorators", "invoke_capability_handler"),
    "invoke_capability_verifier": (".decorators", "invoke_capability_verifier"),
    "PluginManifest": (".manifest", "PluginManifest"),
    "discover_plugins": (".manifest", "discover_plugins"),
    "load_plugin_manifest": (".manifest", "load_plugin_manifest"),
    "DomainPack": (".pack", "DomainPack"),
    "ObserverCallable": (".pack", "ObserverCallable"),
    "ObserverSpec": (".pack", "ObserverSpec"),
    "PackConformanceReport": (".pack", "PackConformanceReport"),
    "RecipeCallable": (".pack", "RecipeCallable"),
    "RecipeSpec": (".pack", "RecipeSpec"),
    "VerifierCallable": (".pack", "VerifierCallable"),
    "VerifierSpec": (".pack", "VerifierSpec"),
    "load_domain_pack": (".pack", "load_domain_pack"),
    "observer": (".pack", "observer"),
    "recipe": (".pack", "recipe"),
    "run_pack_conformance": (".pack", "run_pack_conformance"),
    "verifier": (".pack", "verifier"),
}

__getattr__, __dir__ = attach_lazy(__name__, globals(), _EXPORTS)

__all__ = [
    "AdapterConformanceReport",
    "CapabilityCallable",
    "CapabilityContext",
    "CapabilitySpec",
    "ConformanceCheck",
    "DomainPack",
    "ObserverCallable",
    "ObserverHook",
    "ObserverSpec",
    "PackConformanceReport",
    "PluginManifest",
    "RecipeCallable",
    "RecipeSpec",
    "VerifierCallable",
    "VerifierSpec",
    "capability",
    "commit_point",
    "discover_plugins",
    "invoke_capability_handler",
    "invoke_capability_verifier",
    "load_domain_pack",
    "load_plugin_manifest",
    "observer",
    "recipe",
    "run_adapter_conformance",
    "run_pack_conformance",
    "verifier",
]
