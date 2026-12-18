"""Priority-ordered OS capability registry and Tier P0/P2 capability packs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import attach_lazy

if TYPE_CHECKING:
    from .cli_pack import CliCapabilityAdapter, DEFAULT_ALLOWED_COMMANDS
    from .desktop_uia_pack import (
        ClipboardProviderProtocol,
        DesktopUiaCapabilityAdapter,
        UiaProviderProtocol,
    )
    from .registry import (
        CapabilityProviderEntry,
        CapabilityRegistry,
        TIER_LABELS,
        TIER_P0_API_CLI,
        TIER_P1_BROWSER,
        TIER_P2_UIA,
        TIER_P3_VERIFIED_SKILL,
        TIER_P4_CV_OCR,
        TIER_P5_VLM,
        TIER_P6_RAW_INPUT,
        tier_label,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "CliCapabilityAdapter": (".cli_pack", "CliCapabilityAdapter"),
    "DEFAULT_ALLOWED_COMMANDS": (".cli_pack", "DEFAULT_ALLOWED_COMMANDS"),
    "ClipboardProviderProtocol": (".desktop_uia_pack", "ClipboardProviderProtocol"),
    "DesktopUiaCapabilityAdapter": (".desktop_uia_pack", "DesktopUiaCapabilityAdapter"),
    "UiaProviderProtocol": (".desktop_uia_pack", "UiaProviderProtocol"),
    "CapabilityProviderEntry": (".registry", "CapabilityProviderEntry"),
    "CapabilityRegistry": (".registry", "CapabilityRegistry"),
    "TIER_LABELS": (".registry", "TIER_LABELS"),
    "TIER_P0_API_CLI": (".registry", "TIER_P0_API_CLI"),
    "TIER_P1_BROWSER": (".registry", "TIER_P1_BROWSER"),
    "TIER_P2_UIA": (".registry", "TIER_P2_UIA"),
    "TIER_P3_VERIFIED_SKILL": (".registry", "TIER_P3_VERIFIED_SKILL"),
    "TIER_P4_CV_OCR": (".registry", "TIER_P4_CV_OCR"),
    "TIER_P5_VLM": (".registry", "TIER_P5_VLM"),
    "TIER_P6_RAW_INPUT": (".registry", "TIER_P6_RAW_INPUT"),
    "tier_label": (".registry", "tier_label"),
}

__getattr__, __dir__ = attach_lazy(__name__, globals(), _EXPORTS)

__all__ = [
    "CapabilityProviderEntry",
    "CapabilityRegistry",
    "CliCapabilityAdapter",
    "ClipboardProviderProtocol",
    "DEFAULT_ALLOWED_COMMANDS",
    "DesktopUiaCapabilityAdapter",
    "TIER_LABELS",
    "TIER_P0_API_CLI",
    "TIER_P1_BROWSER",
    "TIER_P2_UIA",
    "TIER_P3_VERIFIED_SKILL",
    "TIER_P4_CV_OCR",
    "TIER_P5_VLM",
    "TIER_P6_RAW_INPUT",
    "UiaProviderProtocol",
    "tier_label",
]
