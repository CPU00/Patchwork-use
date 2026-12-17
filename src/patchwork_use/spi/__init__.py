"""Formal Service Provider Interface (SPI) for third-party capabilities, manifests, and conformance."""

from __future__ import annotations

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
    invoke_capability_handler,
    invoke_capability_verifier,
)
from .manifest import (
    PluginManifest,
    discover_plugins,
    load_plugin_manifest,
)

__all__ = [
    "AdapterConformanceReport",
    "CapabilityCallable",
    "CapabilityContext",
    "CapabilitySpec",
    "ConformanceCheck",
    "ObserverHook",
    "PluginManifest",
    "capability",
    "discover_plugins",
    "invoke_capability_handler",
    "invoke_capability_verifier",
    "load_plugin_manifest",
    "run_adapter_conformance",
]
