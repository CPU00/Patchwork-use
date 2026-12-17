"""Priority-ordered OS capability registry and Tier P0/P2 capability packs."""

from __future__ import annotations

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
