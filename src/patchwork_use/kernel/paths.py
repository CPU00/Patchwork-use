"""Stdlib-only local path guards rejecting UNC and Windows device paths before I/O."""

from __future__ import annotations

import os
from pathlib import Path
import re

_WINDOWS_RESERVED_DEVICES: frozenset[str] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)

_UNC_OR_DEVICE_PREFIX_RE = re.compile(
    r"^(?:\\\\|//|\\\?\?\\|\\\\\?\\|\\\\\.\\|//\?/|//\./)",
    re.IGNORECASE,
)


def is_unc_or_device_path(raw: str | Path) -> bool:
    """Return True if ``raw`` is a UNC share or Windows device path (pure string check, zero I/O)."""
    text = str(raw).strip()
    if not text:
        return False
    if "\x00" in text:
        return True
    if _UNC_OR_DEVICE_PREFIX_RE.match(text) is not None:
        return True
    norm = text.replace("\\", "/")
    if norm.startswith("//"):
        return True
    for seg in norm.split("/"):
        if not seg:
            continue
        stem = seg.split(".", 1)[0].strip().lower()
        if stem in _WINDOWS_RESERVED_DEVICES:
            return True
    return False


def safe_resolve_local_path(raw: str | Path) -> Path | None:
    """Resolve a local path safely, returning ``None`` without touching the OS for UNC/device paths."""
    text = str(raw).strip()
    if not text:
        return None
    if is_unc_or_device_path(text):
        return None
    expanded = os.path.expandvars(os.path.expanduser(text))
    if is_unc_or_device_path(expanded):
        return None
    try:
        return Path(expanded).resolve(strict=False)
    except OSError:
        return None


__all__ = [
    "is_unc_or_device_path",
    "safe_resolve_local_path",
]
