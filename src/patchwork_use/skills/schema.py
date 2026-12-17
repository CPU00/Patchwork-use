"""Verified Skill schema, serialization, and safe parameter templating."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Literal

SkillLifecycle = Literal["candidate", "verified", "degraded", "retired"]
ResolverType = Literal["uia", "dom", "template", "ocr", "vision_grounding", "direct"]
ConditionKind = Literal[
    "file_exists",
    "file_nonempty",
    "json_valid",
    "csv_columns",
    "window_title_contains",
    "dom_selector_visible",
    "db_table_changed",
    "roi_mad_above",
    "process_exit_zero",
]

_VALID_LIFECYCLES: frozenset[str] = frozenset({"candidate", "verified", "degraded", "retired"})
_VALID_RESOLVER_TYPES: frozenset[str] = frozenset(
    {"uia", "dom", "template", "ocr", "vision_grounding", "direct"}
)
_VALID_CONDITION_KINDS: frozenset[str] = frozenset(
    {
        "file_exists",
        "file_nonempty",
        "json_valid",
        "csv_columns",
        "window_title_contains",
        "dom_selector_visible",
        "db_table_changed",
        "roi_mad_above",
        "process_exit_zero",
    }
)
_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_EXACT_PLACEHOLDER_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


def render_params(obj: Any, values: dict[str, Any]) -> Any:
    """Safely substitute ``${param_name}`` placeholders across nested dicts, lists, and strings.

    Unknown placeholders are preserved verbatim so partial rendering never raises ``KeyError``.
    When an entire string is an exact placeholder (e.g. ``"${count}"``), the typed value from
    ``values`` is returned directly; otherwise values are interpolated as strings.
    """
    if not values:
        if isinstance(obj, dict):
            return {k: render_params(v, values) for k, v in obj.items()}
        if isinstance(obj, list):
            return [render_params(item, values) for item in obj]
        if isinstance(obj, tuple):
            return tuple(render_params(item, values) for item in obj)
        return obj

    if isinstance(obj, str):
        exact = _EXACT_PLACEHOLDER_RE.match(obj)
        if exact is not None:
            key = exact.group(1)
            if key in values:
                return values[key]
            return obj

        def _replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key in values:
                return str(values[key])
            return match.group(0)

        return _PLACEHOLDER_RE.sub(_replace, obj)

    if isinstance(obj, dict):
        return {k: render_params(v, values) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render_params(item, values) for item in obj]
    if isinstance(obj, tuple):
        return tuple(render_params(item, values) for item in obj)
    return obj


def _parse_resolver_type(raw: Any) -> ResolverType:
    val = str(raw).strip()
    if val not in _VALID_RESOLVER_TYPES:
        raise ValueError(f"Unsupported ResolverSpec type: {raw!r}")
    return val  # type: ignore[return-value]


def _parse_condition_kind(raw: Any) -> ConditionKind:
    val = str(raw).strip()
    if val not in _VALID_CONDITION_KINDS:
        raise ValueError(f"Unsupported ConditionSpec kind: {raw!r}")
    return val  # type: ignore[return-value]


def _parse_lifecycle(raw: Any) -> SkillLifecycle:
    val = str(raw).strip()
    if val not in _VALID_LIFECYCLES:
        raise ValueError(f"Unsupported SkillLifecycle status: {raw!r}")
    return val  # type: ignore[return-value]


@dataclass(slots=True)
class ResolverSpec:
    """Single target-resolution strategy inside a :class:`TargetBinding`."""

    type: ResolverType
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "params": dict(self.params),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ResolverSpec:
        return cls(
            type=_parse_resolver_type(data.get("type", "direct")),
            params=dict(data.get("params") or {}),
        )


@dataclass(slots=True)
class TargetBinding:
    """Multi-tier deterministic-first target binding for a UI element."""

    target_id: str
    description: str = ""
    resolvers: list[ResolverSpec] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "description": self.description,
            "resolvers": [r.to_dict() for r in self.resolvers],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TargetBinding:
        raw_resolvers = data.get("resolvers") or []
        return cls(
            target_id=str(data.get("target_id", "")),
            description=str(data.get("description", "")),
            resolvers=[ResolverSpec.from_dict(r) for r in raw_resolvers if isinstance(r, dict)],
        )


@dataclass(slots=True)
class ConditionSpec:
    """Machine-verifiable precondition or postcondition specification."""

    kind: ConditionKind
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "params": dict(self.params),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConditionSpec:
        return cls(
            kind=_parse_condition_kind(data.get("kind", "")),
            params=dict(data.get("params") or {}),
        )


@dataclass(slots=True)
class SkillParameter:
    """Typed parameter definition for a parameterized :class:`VerifiedSkill`."""

    name: str
    param_type: str = "string"
    required: bool = True
    default: Any = None
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "param_type": self.param_type,
            "required": bool(self.required),
            "default": self.default,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SkillParameter:
        return cls(
            name=str(data.get("name", "")),
            param_type=str(data.get("param_type", "string")),
            required=bool(data.get("required", True)),
            default=data.get("default"),
            description=str(data.get("description", "")),
        )


@dataclass(slots=True)
class SkillStep:
    """Single deterministic execution step inside a :class:`VerifiedSkill`."""

    step_id: str
    action: str
    target: TargetBinding | None = None
    params: dict[str, Any] = field(default_factory=dict)
    wait_freeze_ms: int = 0
    timeout_ms: int = 5000
    interrupt_handlers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "action": self.action,
            "target": self.target.to_dict() if self.target is not None else None,
            "params": dict(self.params),
            "wait_freeze_ms": int(self.wait_freeze_ms),
            "timeout_ms": int(self.timeout_ms),
            "interrupt_handlers": list(self.interrupt_handlers),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SkillStep:
        raw_target = data.get("target")
        target = TargetBinding.from_dict(raw_target) if isinstance(raw_target, dict) else None
        raw_handlers = data.get("interrupt_handlers") or []
        return cls(
            step_id=str(data.get("step_id", "")),
            action=str(data.get("action", "click")),
            target=target,
            params=dict(data.get("params") or {}),
            wait_freeze_ms=int(data.get("wait_freeze_ms", 0)),
            timeout_ms=int(data.get("timeout_ms", 5000)),
            interrupt_handlers=[str(h) for h in raw_handlers],
        )


@dataclass(slots=True)
class SkillStats:
    """Execution telemetry and reliability counters for a :class:`VerifiedSkill`."""

    runs: int = 0
    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    avg_latency_ms: float = 0.0
    cloud_calls_saved: int = 0
    last_verified_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "runs": int(self.runs),
            "successes": int(self.successes),
            "failures": int(self.failures),
            "consecutive_failures": int(self.consecutive_failures),
            "avg_latency_ms": float(self.avg_latency_ms),
            "cloud_calls_saved": int(self.cloud_calls_saved),
            "last_verified_ms": int(self.last_verified_ms),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SkillStats:
        return cls(
            runs=int(data.get("runs", 0)),
            successes=int(data.get("successes", 0)),
            failures=int(data.get("failures", 0)),
            consecutive_failures=int(data.get("consecutive_failures", 0)),
            avg_latency_ms=float(data.get("avg_latency_ms", 0.0)),
            cloud_calls_saved=int(data.get("cloud_calls_saved", 0)),
            last_verified_ms=int(data.get("last_verified_ms", 0)),
        )


@dataclass(slots=True)
class VerifiedSkill:
    """Parameterized, verifiable deterministic automation skill."""

    skill_id: str
    name: str
    version: int = 1
    description: str = ""
    app_scope: str = "desktop"
    status: SkillLifecycle = "candidate"
    parameters: list[SkillParameter] = field(default_factory=list)
    preconditions: list[ConditionSpec] = field(default_factory=list)
    steps: list[SkillStep] = field(default_factory=list)
    postconditions: list[ConditionSpec] = field(default_factory=list)
    stats: SkillStats = field(default_factory=SkillStats)
    tags: list[str] = field(default_factory=list)

    def resolve_parameter_values(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        """Merge declared parameter defaults with caller-supplied values."""
        merged: dict[str, Any] = {}
        for param in self.parameters:
            if param.default is not None:
                merged[param.name] = param.default
        if values:
            merged.update(values)
        return merged

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "name": self.name,
            "version": int(self.version),
            "description": self.description,
            "app_scope": self.app_scope,
            "status": self.status,
            "parameters": [p.to_dict() for p in self.parameters],
            "preconditions": [c.to_dict() for c in self.preconditions],
            "steps": [s.to_dict() for s in self.steps],
            "postconditions": [c.to_dict() for c in self.postconditions],
            "stats": self.stats.to_dict(),
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VerifiedSkill:
        raw_stats = data.get("stats")
        stats = SkillStats.from_dict(raw_stats) if isinstance(raw_stats, dict) else SkillStats()
        return cls(
            skill_id=str(data.get("skill_id", "")),
            name=str(data.get("name", "")),
            version=int(data.get("version", 1)),
            description=str(data.get("description", "")),
            app_scope=str(data.get("app_scope", "desktop")),
            status=_parse_lifecycle(data.get("status", "candidate")),
            parameters=[
                SkillParameter.from_dict(p) for p in (data.get("parameters") or []) if isinstance(p, dict)
            ],
            preconditions=[
                ConditionSpec.from_dict(c) for c in (data.get("preconditions") or []) if isinstance(c, dict)
            ],
            steps=[SkillStep.from_dict(s) for s in (data.get("steps") or []) if isinstance(s, dict)],
            postconditions=[
                ConditionSpec.from_dict(c) for c in (data.get("postconditions") or []) if isinstance(c, dict)
            ],
            stats=stats,
            tags=[str(t) for t in (data.get("tags") or [])],
        )

    def to_json(self, *, indent: int = 2) -> str:
        """Serialize the skill to a UTF-8 JSON string."""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_json(cls, raw_text: str) -> VerifiedSkill:
        """Deserialize a skill from a JSON string."""
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError("VerifiedSkill JSON must decode to a JSON object.")
        return cls.from_dict(data)

    @classmethod
    def from_json_file(cls, path: Path | str) -> VerifiedSkill:
        """Load a :class:`VerifiedSkill` from a ``.skill.json`` file."""
        file_path = Path(path)
        raw_text = file_path.read_text(encoding="utf-8")
        return cls.from_json(raw_text)


__all__ = [
    "ConditionKind",
    "ConditionSpec",
    "ResolverSpec",
    "ResolverType",
    "SkillLifecycle",
    "SkillParameter",
    "SkillStats",
    "SkillStep",
    "TargetBinding",
    "VerifiedSkill",
    "render_params",
]
