"""Typed SPI decorators and hooks for Patchwork-Use third-party capabilities and observers."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import functools
import inspect
from typing import Any

from ..core.policy import ActionSideEffect
from ..kernel.types import CommitPointSpec

_CTX_PARAM_NAMES: frozenset[str] = frozenset({"ctx", "context", "cap_ctx", "capability_ctx"})
_PARAMS_DICT_NAMES: frozenset[str] = frozenset({"params", "payload", "options", "arguments", "data", "args"})


@dataclass(slots=True)
class CapabilityContext:
    """Runtime execution context passed to SPI capability handlers and verifiers."""

    runtime_dry_run: bool = True
    world_state: dict[str, Any] = field(default_factory=dict)
    action_id: str = ""
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class CapabilitySpec:
    """Declarative specification and optional verify/reconcile hooks for a ``@capability``."""

    name: str
    handler: Callable[..., Any]
    side_effect: ActionSideEffect = "local_write"
    resources: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    tier: int = 0
    timeout_s: float = 30.0
    description: str = ""
    verifier: Callable[..., Any] | None = None
    reconciler: Callable[..., Any] | None = None
    adapter_name: str = "custom_spi"
    commit_point: bool = False
    commit_reason: str = ""
    commit_requires_report: bool = False
    reliability: float = 1.0
    params_schema: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "side_effect": self.side_effect,
            "resources": list(self.resources),
            "permissions": list(self.permissions),
            "tier": int(self.tier),
            "timeout_s": float(self.timeout_s),
            "description": self.description,
            "adapter_name": self.adapter_name,
            "has_verifier": self.verifier is not None,
            "has_reconciler": self.reconciler is not None,
            "commit_point": bool(self.commit_point),
            "commit_reason": self.commit_reason,
            "reliability": float(self.reliability),
            "params_schema": dict(self.params_schema),
        }


@dataclass(slots=True)
class ObserverHook:
    """Read-only external state observer registered via :meth:`PatchworkRuntime.register_observer`."""

    name: str
    fn: Callable[[], dict[str, Any]]
    description: str = ""

    def observe(self) -> dict[str, Any]:
        raw = self.fn()
        return dict(raw) if isinstance(raw, dict) else {"ok": True, "value": raw}


def _wants_ctx_param(param: inspect.Parameter) -> bool:
    if param.name.lower() in _CTX_PARAM_NAMES:
        return True
    ann = param.annotation
    if ann is CapabilityContext:
        return True
    if isinstance(ann, str) and "CapabilityContext" in ann:
        return True
    return False


def _wants_params_dict_param(param: inspect.Parameter) -> bool:
    if param.name.lower() in _PARAMS_DICT_NAMES:
        return True
    ann = param.annotation
    if ann is dict:
        return True
    if isinstance(ann, str) and ann.strip().startswith("dict"):
        return True
    return False


def _normalize_handler_result(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        out = dict(raw)
        out.setdefault("ok", True)
        return out
    if isinstance(raw, bool):
        return {"ok": raw}
    if raw is None:
        return {"ok": True}
    return {"ok": True, "result": raw}


def _inspect_handler_shape(
    fn: Callable[..., Any],
) -> tuple[bool, list[inspect.Parameter], list[inspect.Parameter], bool]:
    sig = inspect.signature(fn)
    pos_params: list[inspect.Parameter] = []
    kw_only: list[inspect.Parameter] = []
    has_var_kw = False
    for param in sig.parameters.values():
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            pos_params.append(param)
        elif param.kind == inspect.Parameter.KEYWORD_ONLY:
            kw_only.append(param)
        elif param.kind == inspect.Parameter.VAR_KEYWORD:
            has_var_kw = True

    expects_ctx = bool(pos_params and _wants_ctx_param(pos_params[0]))
    rest_pos = pos_params[1:] if expects_ctx else pos_params
    return expects_ctx, rest_pos, kw_only, has_var_kw


def invoke_capability_handler(
    fn: Callable[..., Any],
    ctx: CapabilityContext,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Invoke a user capability function ergonomically across supported parameter styles."""
    call_params = dict(params or {})
    expects_ctx, rest_pos, kw_only, has_var_kw = _inspect_handler_shape(fn)

    if (
        len(rest_pos) == 1
        and not has_var_kw
        and not kw_only
        and _wants_params_dict_param(rest_pos[0])
    ):
        raw = fn(ctx, call_params) if expects_ctx else fn(call_params)
    elif has_var_kw:
        raw = fn(ctx, **call_params) if expects_ctx else fn(**call_params)
    elif rest_pos or kw_only:
        pos_only_args = [
            call_params[p.name]
            for p in rest_pos
            if p.kind == inspect.Parameter.POSITIONAL_ONLY and p.name in call_params
        ]
        kw_names = {
            p.name for p in rest_pos if p.kind != inspect.Parameter.POSITIONAL_ONLY
        } | {p.name for p in kw_only}
        filtered_kwargs = {k: v for k, v in call_params.items() if k in kw_names}
        if expects_ctx:
            raw = fn(ctx, *pos_only_args, **filtered_kwargs)
        else:
            raw = fn(*pos_only_args, **filtered_kwargs)
    else:
        raw = fn(ctx) if expects_ctx else fn()

    return _normalize_handler_result(raw)


def invoke_capability_verifier(
    verifier: Callable[..., Any],
    ctx: CapabilityContext,
    result: dict[str, Any],
) -> tuple[bool, str]:
    """Invoke a ``@cap.verify`` hook ergonomically and normalize to ``(ok, detail)``."""
    sig = inspect.signature(verifier)
    pos_params = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_var_args = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())

    if has_var_args or len(pos_params) >= 2:
        raw = verifier(ctx, result)
    elif len(pos_params) == 1:
        if _wants_ctx_param(pos_params[0]):
            raw = verifier(ctx)
        else:
            raw = verifier(result)
    else:
        raw = verifier()

    if isinstance(raw, bool):
        return raw, "" if raw else "CAPABILITY_VERIFICATION_FAILED"
    if isinstance(raw, tuple) and len(raw) >= 2:
        ok = bool(raw[0])
        return ok, str(raw[1])
    if isinstance(raw, dict):
        ok = bool(raw.get("ok", True))
        detail = str(raw.get("reason") or raw.get("detail") or ("" if ok else "CAPABILITY_VERIFICATION_FAILED"))
        return ok, detail
    if hasattr(raw, "ok"):
        ok = bool(getattr(raw, "ok"))
        detail = str(getattr(raw, "summary", getattr(raw, "detail", "")))
        return ok, detail
    ok = bool(raw)
    return ok, "" if ok else "CAPABILITY_VERIFICATION_FAILED"


class CapabilityCallable:
    """Callable wrapper produced by :func:`capability` carrying ``.spec``, ``.verify``, and ``.reconcile``."""

    def __init__(self, spec: CapabilitySpec) -> None:
        self.spec: CapabilitySpec = spec
        self._fn: Callable[..., Any] = spec.handler
        self._capability_spec: CapabilitySpec = spec
        functools.update_wrapper(self, spec.handler)

    def _expects_ctx(self) -> bool:
        expects_ctx, _, _, _ = _inspect_handler_shape(self._fn)
        return expects_ctx

    def _accepts_single_params_dict(self, *, with_ctx: bool) -> bool:
        expects_ctx, rest_pos, kw_only, has_var_kw = _inspect_handler_shape(self._fn)
        if expects_ctx != with_ctx:
            return False
        return (
            len(rest_pos) == 1
            and not has_var_kw
            and not kw_only
            and _wants_params_dict_param(rest_pos[0])
        )

    def invoke_with_context(
        self,
        ctx: CapabilityContext,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Invoke the wrapped capability handler with an explicit :class:`CapabilityContext`."""
        return invoke_capability_handler(self._fn, ctx, params)

    def verify(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        """Register a live-execution verification hook for this capability."""
        self.spec.verifier = fn
        return fn

    def reconcile(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        """Register a crash-resume reconciliation hook for this capability."""
        self.spec.reconciler = fn
        return fn

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if args and isinstance(args[0], CapabilityContext):
            ctx = args[0]
            rest_args = args[1:]
            if not rest_args and self._accepts_single_params_dict(with_ctx=True):
                return self._fn(ctx, dict(kwargs))
            if self._expects_ctx():
                return self._fn(ctx, *rest_args, **kwargs)
            if not rest_args and self._accepts_single_params_dict(with_ctx=False):
                return self._fn(dict(kwargs))
            return self._fn(*rest_args, **kwargs)

        if self._expects_ctx():
            params_arg: dict[str, Any] = dict(kwargs)
            if len(args) == 1 and isinstance(args[0], dict) and not kwargs:
                params_arg = dict(args[0])
                ctx = CapabilityContext(
                    runtime_dry_run=True,
                    world_state={},
                    action_id="direct_call",
                    params=dict(params_arg),
                )
                return self.invoke_with_context(ctx, params_arg)
            ctx = CapabilityContext(
                runtime_dry_run=True,
                world_state={},
                action_id="direct_call",
                params=dict(params_arg),
            )
            if not args:
                return self.invoke_with_context(ctx, params_arg)
            return self._fn(ctx, *args, **kwargs)

        return self._fn(*args, **kwargs)


def capability(
    name: str,
    *,
    side_effect: ActionSideEffect = "local_write",
    resources: Sequence[str] = (),
    permissions: Sequence[str] = (),
    tier: int = 0,
    timeout_s: float = 30.0,
    description: str = "",
    adapter_name: str = "custom_spi",
    commit_point: bool = False,
    commit_reason: str = "",
    commit_requires_report: bool = False,
    reliability: float = 1.0,
    params_schema: dict[str, Any] | None = None,
) -> Callable[[Callable[..., Any]], CapabilityCallable]:
    """Decorator registering a typed capability handler with gateway and verification metadata."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("capability name must be a non-empty string")
    clean_resources = tuple(str(r).strip() for r in resources if r and str(r).strip())
    clean_permissions = tuple(str(p).strip() for p in permissions if p and str(p).strip())

    def _decorator(fn: Callable[..., Any]) -> CapabilityCallable:
        doc = inspect.getdoc(fn) or ""
        first_line = doc.splitlines()[0].strip() if doc else ""
        spec = CapabilitySpec(
            name=clean_name,
            handler=fn,
            side_effect=side_effect,
            resources=clean_resources,
            permissions=clean_permissions,
            tier=int(tier),
            timeout_s=float(timeout_s),
            description=description or first_line,
            adapter_name=adapter_name.strip() or "custom_spi",
            commit_point=bool(commit_point),
            commit_reason=commit_reason,
            commit_requires_report=bool(commit_requires_report),
            reliability=max(0.0, min(1.0, float(reliability))),
            params_schema=dict(params_schema or {}),
        )
        return CapabilityCallable(spec)

    return _decorator


def commit_point(
    reason: str = "",
    *,
    requires_report: bool = False,
) -> Callable[[CapabilityCallable], CapabilityCallable]:
    """Decorator marking a ``@capability`` as a domain commit point requiring explicit confirmation."""

    def _decorator(cap: CapabilityCallable) -> CapabilityCallable:
        if not isinstance(cap, CapabilityCallable):
            raise TypeError("@commit_point must decorate a @capability callable")
        cap.spec.commit_point = True
        cap.spec.commit_reason = reason or cap.spec.commit_reason
        cap.spec.commit_requires_report = bool(requires_report)
        setattr(
            cap,
            "_commit_point_spec",
            CommitPointSpec(
                capability=cap.spec.name,
                reason=cap.spec.commit_reason,
                requires_report=cap.spec.commit_requires_report,
            ),
        )
        return cap

    return _decorator


__all__ = [
    "CapabilityCallable",
    "CapabilityContext",
    "CapabilitySpec",
    "ObserverHook",
    "capability",
    "commit_point",
    "invoke_capability_handler",
    "invoke_capability_verifier",
]
