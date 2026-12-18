"""Domain Pack SPI: @observer, @verifier, @recipe, DomainPack container, loader, and conformance."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import functools
import importlib
import inspect
from pathlib import Path
from typing import Any

from ..core.gateway import ActionGateway, ActionIntent
from ..kernel.contracts import SnapshotProviderProtocol
from ..kernel.types import CommitPointSpec, StateEntity
from .conformance import ConformanceCheck
from .decorators import CapabilityCallable, CapabilityContext, CapabilitySpec, invoke_capability_handler
from .manifest import PluginManifest, load_plugin_manifest


@dataclass(slots=True)
class ObserverSpec:
    """Declarative metadata for a domain ``@observer`` emitting typed :class:`StateEntity` items."""

    scope: str
    handler: Callable[[], Any]
    name: str = ""
    detail: str = "semantic"
    source: str = "native_api"
    reliability: float = 1.0
    description: str = ""
    primary: bool = True

    def observe(self) -> list[StateEntity]:
        raw = self.handler()
        return _normalize_observer_entities(
            raw,
            scope=self.scope,
            source=self.source,
            reliability=self.reliability,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name or self.scope,
            "scope": self.scope,
            "detail": self.detail,
            "source": self.source,
            "reliability": float(self.reliability),
            "primary": bool(self.primary),
            "description": self.description,
        }


class ObserverCallable:
    """Callable wrapper produced by :func:`observer`."""

    def __init__(self, spec: ObserverSpec) -> None:
        self.spec = spec
        self._fn = spec.handler
        functools.update_wrapper(self, spec.handler)

    def observe(self) -> list[StateEntity]:
        return self.spec.observe()

    def __call__(self) -> list[StateEntity]:
        return self.spec.observe()


@dataclass(slots=True)
class VerifierSpec:
    """Declarative metadata for a domain ``@verifier`` predicate."""

    name: str
    handler: Callable[..., Any]
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description}


class VerifierCallable:
    """Callable wrapper produced by :func:`verifier`."""

    def __init__(self, spec: VerifierSpec) -> None:
        self.spec = spec
        self._fn = spec.handler
        functools.update_wrapper(self, spec.handler)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._fn(*args, **kwargs)


@dataclass(slots=True)
class RecipeSpec:
    """Declarative metadata for a parameterized domain ``@recipe``."""

    name: str
    handler: Callable[..., Any]
    description: str = ""
    params_schema: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "params_schema": dict(self.params_schema),
        }


class RecipeCallable:
    """Callable wrapper produced by :func:`recipe`."""

    def __init__(self, spec: RecipeSpec) -> None:
        self.spec = spec
        self._fn = spec.handler
        functools.update_wrapper(self, spec.handler)

    def invoke(self, pw: Any, params: dict[str, Any] | None = None) -> Any:
        call_params = dict(params or {})
        sig = inspect.signature(self._fn)
        pos = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if len(pos) == 2 and not has_var_kw and pos[1].name in ("params", "args", "options", "payload"):
            return self._fn(pw, call_params)
        if has_var_kw:
            return self._fn(pw, **call_params)
        kw_names = {
            p.name
            for p in sig.parameters.values()
            if p.name != (pos[0].name if pos else "")
            and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        filtered = {k: v for k, v in call_params.items() if k in kw_names}
        return self._fn(pw, **filtered)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._fn(*args, **kwargs)


def _normalize_observer_entities(
    raw: Any,
    *,
    scope: str,
    source: str,
    reliability: float,
) -> list[StateEntity]:
    if raw is None:
        return []
    if isinstance(raw, StateEntity):
        return [raw]
    if isinstance(raw, list):
        out: list[StateEntity] = []
        for idx, item in enumerate(raw):
            if isinstance(item, StateEntity):
                out.append(item)
            elif isinstance(item, dict):
                ent_id = str(item.get("entity_id") or item.get("id") or f"item_{idx}")
                kind = str(item.get("kind") or scope.split(".")[-1] or "entity")
                attrs = (
                    dict(item["attributes"])
                    if isinstance(item.get("attributes"), dict)
                    else {
                        k: v
                        for k, v in item.items()
                        if k not in ("scope", "entity_id", "kind", "source", "confidence")
                    }
                )
                out.append(
                    StateEntity(
                        scope=str(item.get("scope") or scope),
                        entity_id=ent_id,
                        kind=kind,
                        attributes=attrs,
                        source=str(item.get("source") or source),
                        confidence=float(item.get("confidence", reliability)),
                    )
                )
        return out
    if isinstance(raw, dict):
        ent_id = str(raw.get("entity_id") or raw.get("id") or "state")
        kind = str(raw.get("kind") or scope.split(".")[-1] or "state")
        attrs = (
            dict(raw["attributes"])
            if isinstance(raw.get("attributes"), dict)
            else {
                k: v
                for k, v in raw.items()
                if k not in ("scope", "entity_id", "kind", "source", "confidence")
            }
        )
        return [
            StateEntity(
                scope=str(raw.get("scope") or scope),
                entity_id=ent_id,
                kind=kind,
                attributes=attrs,
                source=str(raw.get("source") or source),
                confidence=float(raw.get("confidence", reliability)),
            )
        ]
    return [
        StateEntity(
            scope=scope,
            entity_id="value",
            kind="scalar",
            attributes={"value": raw},
            source=source,
            confidence=reliability,
        )
    ]


def observer(
    scope: str,
    *,
    name: str = "",
    detail: str = "semantic",
    source: str = "native_api",
    reliability: float = 1.0,
    description: str = "",
    primary: bool = True,
) -> Callable[[Callable[[], Any]], ObserverCallable]:
    """Decorator declaring a typed domain observer feeding :class:`WorldModel`."""
    clean_scope = scope.strip()
    if not clean_scope:
        raise ValueError("observer scope must be a non-empty string")

    def _decorator(fn: Callable[[], Any]) -> ObserverCallable:
        doc = inspect.getdoc(fn) or ""
        first_line = doc.splitlines()[0].strip() if doc else ""
        spec = ObserverSpec(
            scope=clean_scope,
            handler=fn,
            name=name.strip() or fn.__name__,
            detail=detail.strip() or "semantic",
            source=source.strip() or "native_api",
            reliability=max(0.0, min(1.0, float(reliability))),
            description=description or first_line,
            primary=bool(primary),
        )
        return ObserverCallable(spec)

    return _decorator


def verifier(
    name: str,
    *,
    description: str = "",
) -> Callable[[Callable[..., Any]], VerifierCallable]:
    """Decorator declaring a named domain verifier usable in expectations and ``verify()``."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("verifier name must be a non-empty string")

    def _decorator(fn: Callable[..., Any]) -> VerifierCallable:
        doc = inspect.getdoc(fn) or ""
        first_line = doc.splitlines()[0].strip() if doc else ""
        spec = VerifierSpec(
            name=clean_name,
            handler=fn,
            description=description or first_line,
        )
        return VerifierCallable(spec)

    return _decorator


def recipe(
    name: str,
    *,
    description: str = "",
    params_schema: dict[str, Any] | None = None,
) -> Callable[[Callable[..., Any]], RecipeCallable]:
    """Decorator declaring a parameterized domain recipe."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("recipe name must be a non-empty string")

    def _decorator(fn: Callable[..., Any]) -> RecipeCallable:
        doc = inspect.getdoc(fn) or ""
        first_line = doc.splitlines()[0].strip() if doc else ""
        spec = RecipeSpec(
            name=clean_name,
            handler=fn,
            description=description or first_line,
            params_schema=dict(params_schema or {}),
        )
        return RecipeCallable(spec)

    return _decorator


@dataclass(slots=True)
class DomainPack:
    """Installable domain pack bundling manifest, capabilities, observers, verifiers, and recipes."""

    manifest: PluginManifest
    capabilities: list[CapabilityCallable | CapabilitySpec] = field(default_factory=list)
    observers: list[ObserverCallable | ObserverSpec] = field(default_factory=list)
    verifiers: list[VerifierCallable | VerifierSpec] = field(default_factory=list)
    recipes: list[RecipeCallable | RecipeSpec] = field(default_factory=list)
    commit_points: dict[str, CommitPointSpec] = field(default_factory=dict)
    snapshot_provider: SnapshotProviderProtocol | None = None
    fixtures_path: Path | None = None
    on_open: Callable[..., Any] | None = None
    on_close: Callable[..., Any] | None = None

    def __post_init__(self) -> None:
        # Auto-collect commit_point declarations from capabilities and manifest
        for cap in self.capabilities:
            spec = cap.spec if isinstance(cap, CapabilityCallable) else cap
            if spec.commit_point and spec.name.lower() not in self.commit_points:
                self.commit_points[spec.name.lower()] = CommitPointSpec(
                    capability=spec.name,
                    reason=spec.commit_reason,
                    requires_report=spec.commit_requires_report,
                )
        for cp_name in self.manifest.commit_points:
            key = cp_name.strip().lower()
            if key and key not in self.commit_points:
                self.commit_points[key] = CommitPointSpec(capability=cp_name.strip())

    def capability_specs(self) -> list[CapabilitySpec]:
        return [cap.spec if isinstance(cap, CapabilityCallable) else cap for cap in self.capabilities]

    def observer_specs(self) -> list[ObserverSpec]:
        return [obs.spec if isinstance(obs, ObserverCallable) else obs for obs in self.observers]

    def verifier_specs(self) -> list[VerifierSpec]:
        return [ver.spec if isinstance(ver, VerifierCallable) else ver for ver in self.verifiers]

    def recipe_specs(self) -> list[RecipeSpec]:
        return [rec.spec if isinstance(rec, RecipeCallable) else rec for rec in self.recipes]

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.manifest.name,
            "version": self.manifest.version,
            "description": self.manifest.description,
            "capabilities": sorted({s.name for s in self.capability_specs()}),
            "observers": [s.scope for s in self.observer_specs()],
            "verifiers": [s.name for s in self.verifier_specs()],
            "recipes": [s.name for s in self.recipe_specs()],
            "commit_points": sorted(self.commit_points.keys()),
            "has_snapshot_provider": self.snapshot_provider is not None,
        }


def load_domain_pack(target: DomainPack | Path | str | Callable[[], DomainPack]) -> DomainPack:
    """Load a :class:`DomainPack` from an instance, factory callable, ``module:attr``, or plugin dir."""
    if isinstance(target, DomainPack):
        return target
    if callable(target):
        pack = target()
        if not isinstance(pack, DomainPack):
            raise TypeError(f"Pack factory returned {type(pack).__name__}, expected DomainPack")
        return pack

    raw = str(target).strip()
    if ":" in raw and not Path(raw).exists():
        mod_name, _, attr_name = raw.partition(":")
        mod = importlib.import_module(mod_name.strip())
        obj = getattr(mod, attr_name.strip())
        return load_domain_pack(obj)

    path = Path(raw)
    if path.exists():
        manifest = load_plugin_manifest(path)
        if not manifest.entry_point:
            raise ValueError(f"Plugin manifest {manifest.source_path} does not define entry_point")
        return load_domain_pack(manifest.entry_point)

    mod = importlib.import_module(raw)
    for attr in ("create_pack", "create_example_pack", "PACK"):
        if hasattr(mod, attr):
            return load_domain_pack(getattr(mod, attr))
    raise ValueError(f"Unable to locate DomainPack factory in {raw!r}")


@dataclass(slots=True)
class PackConformanceReport:
    """Aggregated conformance report for a :class:`DomainPack`."""

    ok: bool
    pack_name: str
    checks: list[ConformanceCheck] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "pack_name": self.pack_name,
            "checks": [chk.to_dict() for chk in self.checks],
        }


def run_pack_conformance(pack: DomainPack) -> PackConformanceReport:
    """Verify that ``pack`` satisfies all Domain Pack SPI contracts safely."""
    checks: list[ConformanceCheck] = []

    # 1. manifest_valid
    m_errors = pack.manifest.validate()
    checks.append(
        ConformanceCheck(
            name="manifest_valid",
            ok=len(m_errors) == 0,
            detail="ok" if not m_errors else "; ".join(m_errors),
        )
    )

    # 2. capabilities_declared_and_callable
    cap_specs = pack.capability_specs()
    cap_names = {s.name for s in cap_specs}
    missing_caps = [c for c in pack.manifest.capabilities if c not in cap_names]
    dry_run_ok = True
    dry_detail = ""
    if cap_specs:
        probe_spec = cap_specs[0]
        try:
            ctx = CapabilityContext(runtime_dry_run=True, action_id="pack_conformance_probe")
            res = invoke_capability_handler(probe_spec.handler, ctx, {})
            dry_run_ok = isinstance(res, dict)
        except Exception as exc:  # noqa: BLE001
            # Missing required params is acceptable; unhandled crash on dry_run with empty args is noted
            dry_run_ok = isinstance(exc, TypeError)
            dry_detail = f"probe={probe_spec.name}: {type(exc).__name__}"
    caps_ok = bool(cap_specs) and not missing_caps and dry_run_ok
    checks.append(
        ConformanceCheck(
            name="capabilities_declared_and_callable",
            ok=caps_ok,
            detail=f"count={len(cap_specs)}, missing={missing_caps}, {dry_detail}".strip(", "),
        )
    )

    # 3. observers_emit_valid_entities
    obs_specs = pack.observer_specs()
    obs_ok = True
    obs_count = 0
    obs_err = ""
    for ospec in obs_specs:
        try:
            ents = ospec.observe()
            if not isinstance(ents, list):
                obs_ok = False
                obs_err = f"{ospec.scope} did not return list"
                break
            for ent in ents:
                if (
                    not isinstance(ent, StateEntity)
                    or not ent.scope
                    or not ent.entity_id
                    or not (0.0 <= float(ent.confidence) <= 1.0)
                ):
                    obs_ok = False
                    obs_err = f"invalid StateEntity from {ospec.scope}"
                    break
            obs_count += len(ents)
        except Exception as exc:  # noqa: BLE001
            obs_ok = False
            obs_err = f"{ospec.scope}: {type(exc).__name__}: {exc}"
            break
    checks.append(
        ConformanceCheck(
            name="observers_emit_valid_entities",
            ok=obs_ok,
            detail=obs_err or f"observers={len(obs_specs)}, entities={obs_count}",
        )
    )

    # 4. commit_points_gated
    cp_ok = True
    cp_detail = "none"
    if pack.commit_points:
        probe_cap = next(iter(pack.commit_points.keys()))
        gw = ActionGateway(dry_run=False, profile="fast", commit_points=pack.commit_points)
        called = 0

        def _should_not_run() -> dict[str, Any]:
            nonlocal called
            called += 1
            return {"ok": True}

        dec = gw.dispatch(
            ActionIntent(
                action_id="conformance_cp_probe",
                source="conformance",
                capability=probe_cap,
                dry_run=False,
            ),
            _should_not_run,
        )
        cp_ok = (
            (not dec.ok)
            and (not dec.executed)
            and dec.blocked_reason == "COMMIT_POINT_CONFIRMATION_REQUIRED"
            and called == 0
        )
        cp_detail = f"probed={probe_cap}, blocked_reason={dec.blocked_reason}, called={called}"
    checks.append(
        ConformanceCheck(
            name="commit_points_gated",
            ok=cp_ok,
            detail=cp_detail,
        )
    )

    # 5. verifiers_and_recipes_registered
    ver_specs = pack.verifier_specs()
    rec_specs = pack.recipe_specs()
    vr_ok = all(callable(v.handler) and bool(v.name) for v in ver_specs) and all(
        callable(r.handler) and bool(r.name) for r in rec_specs
    )
    checks.append(
        ConformanceCheck(
            name="verifiers_and_recipes_registered",
            ok=vr_ok,
            detail=f"verifiers={len(ver_specs)}, recipes={len(rec_specs)}",
        )
    )

    # 6. snapshot_rollback_contract
    snap_ok = True
    snap_detail = "not_configured"
    if pack.snapshot_provider is not None:
        try:
            sid = pack.snapshot_provider.take_snapshot()
            restored = bool(pack.snapshot_provider.restore_snapshot(sid))
            snap_ok = bool(sid) and restored
            snap_detail = f"snapshot_id={sid}, restored={restored}"
        except Exception as exc:  # noqa: BLE001
            snap_ok = False
            snap_detail = f"{type(exc).__name__}: {exc}"
    checks.append(
        ConformanceCheck(
            name="snapshot_rollback_contract",
            ok=snap_ok,
            detail=snap_detail,
        )
    )

    return PackConformanceReport(
        ok=all(c.ok for c in checks),
        pack_name=pack.manifest.name,
        checks=checks,
    )


__all__ = [
    "DomainPack",
    "ObserverCallable",
    "ObserverSpec",
    "PackConformanceReport",
    "RecipeCallable",
    "RecipeSpec",
    "VerifierCallable",
    "VerifierSpec",
    "load_domain_pack",
    "observer",
    "recipe",
    "run_pack_conformance",
    "verifier",
]
