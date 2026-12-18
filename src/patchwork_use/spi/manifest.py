"""Plugin manifest schema, validation, loading, and discovery for Patchwork-Use SPI."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any

_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _str_list(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(item).strip() for item in raw]


@dataclass(slots=True)
class PluginManifest:
    """Declarative metadata manifest (``patchwork.plugin.json``) for a Patchwork-Use plugin."""

    name: str
    version: str
    capabilities: list[str] = field(default_factory=list)
    observations: list[str] = field(default_factory=list)
    resources: list[str] = field(default_factory=list)
    permissions: list[str] = field(default_factory=list)
    supports: list[str] = field(default_factory=list)
    entry_point: str = ""
    description: str = ""
    source_path: str = ""
    commit_points: list[str] = field(default_factory=list)
    verifiers: list[str] = field(default_factory=list)
    recipes: list[str] = field(default_factory=list)

    def validate(self) -> list[str]:
        """Validate manifest structure and return a list of validation error messages."""
        errors: list[str] = []
        clean_name = self.name.strip() if isinstance(self.name, str) else ""
        if not clean_name:
            errors.append("name must be a non-empty string")
        elif _PLUGIN_NAME_RE.match(clean_name) is None:
            errors.append(
                f"name {clean_name!r} must start with alphanumeric and contain only [A-Za-z0-9_.-]"
            )

        clean_ver = self.version.strip() if isinstance(self.version, str) else ""
        if not clean_ver:
            errors.append("version must be a non-empty string")

        for field_name in (
            "capabilities",
            "observations",
            "resources",
            "permissions",
            "supports",
            "commit_points",
            "verifiers",
            "recipes",
        ):
            val = getattr(self, field_name)
            if not isinstance(val, list):
                errors.append(f"{field_name} must be a list of strings")
                continue
            if any(not isinstance(item, str) or not item.strip() for item in val):
                errors.append(f"{field_name} must not contain empty or non-string entries")

        if not self.capabilities and not self.observations:
            errors.append("manifest must declare at least one capability or observation")

        return errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "capabilities": list(self.capabilities),
            "observations": list(self.observations),
            "resources": list(self.resources),
            "permissions": list(self.permissions),
            "supports": list(self.supports),
            "entry_point": self.entry_point,
            "description": self.description,
            "source_path": self.source_path,
            "commit_points": list(self.commit_points),
            "verifiers": list(self.verifiers),
            "recipes": list(self.recipes),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, source_path: str = "") -> PluginManifest:
        return cls(
            name=str(data.get("name", "")).strip(),
            version=str(data.get("version", "")).strip(),
            capabilities=_str_list(data.get("capabilities")),
            observations=_str_list(data.get("observations")),
            resources=_str_list(data.get("resources")),
            permissions=_str_list(data.get("permissions")),
            supports=_str_list(data.get("supports")),
            entry_point=str(data.get("entry_point", "")).strip(),
            description=str(data.get("description", "")).strip(),
            source_path=source_path or str(data.get("source_path", "")).strip(),
            commit_points=_str_list(data.get("commit_points")),
            verifiers=_str_list(data.get("verifiers")),
            recipes=_str_list(data.get("recipes")),
        )


def load_plugin_manifest(path: Path | str) -> PluginManifest:
    """Load a :class:`PluginManifest` from ``patchwork.plugin.json`` (or a plugin directory)."""
    candidate = Path(path)
    if candidate.is_dir():
        candidate = candidate / "patchwork.plugin.json"
    if not candidate.is_file():
        raise FileNotFoundError(f"Plugin manifest not found: {candidate}")
    raw = json.loads(candidate.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Plugin manifest {candidate} must decode to a JSON object")
    return PluginManifest.from_dict(raw, source_path=str(candidate.resolve()))


def discover_plugins(search_dirs: Sequence[Path | str]) -> list[PluginManifest]:
    """Recursively discover all ``patchwork.plugin.json`` manifests under ``search_dirs``."""
    seen: set[Path] = set()
    manifests: list[PluginManifest] = []
    for raw_dir in search_dirs:
        root = Path(raw_dir)
        if not root.is_dir():
            continue
        for manifest_path in sorted(root.rglob("patchwork.plugin.json")):
            resolved = manifest_path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            manifests.append(load_plugin_manifest(resolved))
    return manifests


__all__ = [
    "PluginManifest",
    "discover_plugins",
    "load_plugin_manifest",
]
