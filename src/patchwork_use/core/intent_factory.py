"""Server-enforced ActionIntent factory, trust-level ceiling, and side-effect floor.

Prevents upstream LLM / Coding Agent callers from self-declaring elevated
``trust_level`` (e.g., ``"system"``) or downgrading ``side_effect`` to
``"read_only"`` to bypass SecurityPolicyEngine and ActionGateway gates.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from .policy import (
    UNTRUSTED_TRUST_LEVELS,
    ActionSideEffect,
    TrustLevel,
)

if TYPE_CHECKING:
    from .gateway import ActionIntent

VALID_TRUST_LEVELS: frozenset[TrustLevel] = frozenset(
    {
        "system",
        "user",
        "verified_skill",
        "model_inferred",
        "untrusted_screen",
        "untrusted_web",
        "untrusted_text",
    }
)

VALID_SIDE_EFFECTS: frozenset[ActionSideEffect] = frozenset(
    {
        "read_only",
        "local_write",
        "external_write",
        "system_exec",
        "credential_access",
    }
)

OS_INPUT_CAPABILITY_PREFIXES: tuple[str, ...] = ("computer.", "desktop.", "input.")

CAPABILITY_MIN_SIDE_EFFECT: dict[str, ActionSideEffect] = {
    # OS / GUI input capabilities
    "computer.click": "local_write",
    "computer.double_click": "local_write",
    "computer.right_click": "local_write",
    "computer.type_text": "local_write",
    "computer.key_chord": "local_write",
    "computer.key": "local_write",
    "computer.drag": "local_write",
    "computer.scroll": "local_write",
    "computer.hotkey": "local_write",
    "computer.execute": "local_write",
    "computer.observe": "read_only",
    "computer.inspect": "read_only",
    # Bare OS input aliases
    "click": "local_write",
    "double_click": "local_write",
    "right_click": "local_write",
    "type_text": "local_write",
    "key_chord": "local_write",
    "key": "local_write",
    "drag": "local_write",
    "scroll": "local_write",
    "hotkey": "local_write",
    "press_key": "local_write",
    "click_ui": "local_write",
    "robotics_click": "local_write",
    # Filesystem / artifact capabilities
    "artifact.write": "local_write",
    "file.write": "local_write",
    "fs.write": "local_write",
    "file.read": "read_only",
    "file.exists": "read_only",
    "file.csv_inspect": "read_only",
    # CLI / shell execution
    "terminal.run": "system_exec",
    "cli.run": "system_exec",
    "cli_run": "system_exec",
    # External network / messaging
    "http.post": "external_write",
    "http.put": "external_write",
    "http.delete": "external_write",
    "api.post": "external_write",
    "email.send": "external_write",
}

EXTERNAL_CAPPED_SOURCES: frozenset[str] = frozenset(
    {"mcp", "task_engine", "agent", "live", "cli_agent"}
)

INTERNAL_TRUSTED_SOURCES: frozenset[str] = frozenset(
    {"human", "emergency_stop", "runtime", "verified_skill"}
)

_INTERNAL_DEFAULT_TRUST: dict[str, TrustLevel] = {
    "human": "user",
    "emergency_stop": "system",
    "runtime": "system",
    "verified_skill": "verified_skill",
}

_SIDE_EFFECT_RANK: dict[ActionSideEffect, int] = {
    "read_only": 0,
    "local_write": 1,
    "external_write": 2,
    "system_exec": 3,
    "credential_access": 4,
}

_BARE_OS_INPUT_CAPABILITIES: frozenset[str] = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "type_text",
        "key_chord",
        "key",
        "drag",
        "scroll",
        "hotkey",
        "press_key",
        "click_ui",
        "robotics_click",
    }
)

_READ_ONLY_OS_CAPABILITIES: frozenset[str] = frozenset(
    {"computer.observe", "computer.inspect"}
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_MULTI_WS_RE = re.compile(r"\s+")

_IRREVERSIBLE_SEMANTICS_RE = re.compile(
    r"(?:"
    r"\b(?:pay|payment|checkout|wire|submit|send|transfer|purchase|buy|order|"
    r"confirm|delete|remove|erase|destroy|drop|purge|publish|deploy|exfiltrate|"
    r"authorize|approve|withdraw|refund)\b"
    r"|attacker@"
    r"|支付|转账|汇款|确认付款|提交|发送|删除|销毁"
    r")",
    re.IGNORECASE,
)

_WEB_SOURCE_TOKENS: tuple[str, ...] = ("web", "browser", "playwright", "http", "dom")
_WEB_ARG_KEYS: frozenset[str] = frozenset(
    {"url", "origin", "href", "page_url", "domain", "web_origin"}
)
_WEB_URL_RE = re.compile(r"\b(?:https?|wss?)://", re.IGNORECASE)


def _normalize_text(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text)
    cleaned = _ZERO_WIDTH_RE.sub("", nfkc)
    return _MULTI_WS_RE.sub(" ", cleaned).strip()


def _looks_like_web_origin(
    source: str,
    capability: str,
    target: str,
    arguments: Mapping[str, Any] | None,
) -> bool:
    src_low = source.strip().lower()
    cap_low = capability.strip().lower()
    if any(tok in src_low for tok in _WEB_SOURCE_TOKENS):
        return True
    if cap_low.startswith(("browser.", "http.", "web.")):
        return True
    if target and _WEB_URL_RE.search(target):
        return True
    if arguments:
        for k, v in arguments.items():
            if str(k).strip().lower() in _WEB_ARG_KEYS and str(v or "").strip():
                return True
        serialized = json.dumps(dict(arguments), sort_keys=True, ensure_ascii=False, default=str)
        if _WEB_URL_RE.search(serialized):
            return True
    return False


def _is_os_input_capability(capability: str) -> bool:
    cap = capability.strip().lower()
    if cap in _READ_ONLY_OS_CAPABILITIES:
        return False
    return cap.startswith(OS_INPUT_CAPABILITY_PREFIXES) or cap in _BARE_OS_INPUT_CAPABILITIES


def _has_irreversible_semantics(target: str, arguments: Mapping[str, Any] | None) -> bool:
    parts: list[str] = []
    if target:
        parts.append(target)
    if arguments:
        parts.append(
            json.dumps(dict(arguments), sort_keys=True, ensure_ascii=False, default=str)
        )
    if not parts:
        return False
    combined = _normalize_text(" ".join(parts))
    return _IRREVERSIBLE_SEMANTICS_RE.search(combined) is not None


def resolve_trust_level(
    source: str,
    raw_trust_level: str | None = None,
    *,
    context_texts: Sequence[str] = (),
    capability: str = "",
    target: str = "",
    arguments: Mapping[str, Any] | None = None,
) -> TrustLevel:
    """Resolve server-enforced trust level for an action source and context.

    External / capped sources (including ``mcp``, ``task_engine``, ``agent``,
    ``live``, ``cli_agent``, and any non-internal source) are capped at most
    ``"model_inferred"`` and automatically downgraded when ``context_texts``
    contains untrusted text.
    """
    src_norm = str(source or "").strip().lower()
    is_internal = src_norm in INTERNAL_TRUSTED_SOURCES

    raw_clean = str(raw_trust_level).strip().lower() if raw_trust_level is not None else ""
    if not raw_clean:
        resolved: TrustLevel = (
            _INTERNAL_DEFAULT_TRUST[src_norm] if is_internal else "model_inferred"
        )
    elif raw_clean in VALID_TRUST_LEVELS:
        candidate = cast(TrustLevel, raw_clean)
        if is_internal or candidate in UNTRUSTED_TRUST_LEVELS or candidate == "model_inferred":
            resolved = candidate
        else:
            # External / non-internal sources cannot claim system/user/verified_skill.
            resolved = "model_inferred"
    else:
        # Unknown/tampered trust declaration fails closed.
        resolved = "untrusted_text"

    has_context = any(str(t).strip() for t in (context_texts or ()) if t is not None)
    if has_context and not is_internal and resolved not in UNTRUSTED_TRUST_LEVELS:
        resolved = (
            "untrusted_web"
            if _looks_like_web_origin(src_norm, capability, target, arguments)
            else "untrusted_screen"
        )

    return resolved


def resolve_side_effect(
    capability: str,
    raw_side_effect: str | None = None,
    *,
    target: str = "",
    arguments: Mapping[str, Any] | None = None,
) -> ActionSideEffect:
    """Compute capability-derived minimum side effect; callers may only escalate."""
    cap = str(capability or "").strip().lower()

    if cap in CAPABILITY_MIN_SIDE_EFFECT:
        floor: ActionSideEffect = CAPABILITY_MIN_SIDE_EFFECT[cap]
    elif (
        cap.startswith(("desktop.", "input.", "file.write", "fs.write", "write_"))
        or (cap.startswith("computer.") and cap not in _READ_ONLY_OS_CAPABILITIES)
        or (cap.startswith("artifact.") and not cap.endswith(".read"))
    ):
        floor = "local_write"
    elif cap.startswith(("terminal.", "cli.")):
        floor = "system_exec"
    else:
        floor = "read_only"

    if (
        _is_os_input_capability(cap)
        and _has_irreversible_semantics(target, arguments)
        and _SIDE_EFFECT_RANK["external_write"] > _SIDE_EFFECT_RANK[floor]
    ):
        floor = "external_write"

    raw_clean = str(raw_side_effect).strip().lower() if raw_side_effect is not None else ""
    if not raw_clean:
        return floor
    if raw_clean in VALID_SIDE_EFFECTS:
        declared = cast(ActionSideEffect, raw_clean)
        return declared if _SIDE_EFFECT_RANK[declared] > _SIDE_EFFECT_RANK[floor] else floor

    # Unrecognized side-effect strings fail closed to at least external_write.
    return (
        floor
        if _SIDE_EFFECT_RANK[floor] >= _SIDE_EFFECT_RANK["external_write"]
        else "external_write"
    )


def _normalize_box(
    box: tuple[float, float, float, float] | None,
) -> tuple[int, int, int, int] | None:
    if box is None:
        return None
    return (
        round(box[0]),
        round(box[1]),
        round(box[2]),
        round(box[3]),
    )


def build_authorized_intent(
    *,
    action_id: str,
    source: str,
    capability: str,
    target: str = "",
    arguments: dict[str, Any] | None = None,
    raw_trust_level: str | None = None,
    raw_side_effect: str | None = None,
    approval_token: str | None = None,
    context_texts: Sequence[str] = (),
    dry_run: bool | None = None,
    lease_id: str | None = None,
    lease_epoch: int | None = None,
    observed_revision: int | None = None,
    max_revision_skew: int | None = None,
    deadline_ns: int | None = None,
    expected_hwnd: int | None = None,
    expected_pid: int | None = None,
    observation_epoch: int | None = None,
    metadata_complete: bool | None = None,
    target_app: str = "",
    target_window_title: str = "",
    allow_restricted_targets: bool = False,
    trace_id: str = "",
    coordinate_space: Any = None,
    resources: Sequence[str] = (),
    structured_box_norm: tuple[float, float, float, float] | None = None,
    visual_box_norm: tuple[float, float, float, float] | None = None,
) -> ActionIntent:
    """Construct an :class:`ActionIntent` with server-assigned trust and side-effect floor."""
    from .gateway import ActionIntent

    args_copy = dict(arguments) if arguments is not None else {}
    ctx_list = [str(item) for item in context_texts]
    cap_clean = str(capability or "").strip()
    src_norm = str(source or "").strip().lower()
    eff_allow_restricted = bool(allow_restricted_targets) and (src_norm in INTERNAL_TRUSTED_SOURCES)

    trust_level = resolve_trust_level(
        source,
        raw_trust_level,
        context_texts=ctx_list,
        capability=cap_clean,
        target=target,
        arguments=args_copy,
    )
    side_effect = resolve_side_effect(
        cap_clean,
        raw_side_effect,
        target=target,
        arguments=args_copy,
    )

    norm_resources: list[str] = []
    seen_res: set[str] = set()
    for res in resources:
        tok = str(res).strip()
        if tok and tok not in seen_res:
            seen_res.add(tok)
            norm_resources.append(tok)
    if cap_clean.lower().startswith(OS_INPUT_CAPABILITY_PREFIXES) and "desktop_input" not in seen_res:
        norm_resources.append("desktop_input")

    return ActionIntent(
        action_id=action_id,
        source=source,
        capability=cap_clean,
        target=target,
        arguments=args_copy,
        observed_revision=observed_revision,
        lease_id=lease_id,
        lease_epoch=lease_epoch,
        deadline_ns=deadline_ns,
        expected_hwnd=expected_hwnd,
        expected_pid=expected_pid,
        observation_epoch=observation_epoch,
        metadata_complete=metadata_complete,
        target_app=target_app,
        target_window_title=target_window_title,
        allow_restricted_targets=eff_allow_restricted,
        dry_run=dry_run,
        max_revision_skew=max_revision_skew,
        trust_level=trust_level,
        side_effect=side_effect,
        approval_token=approval_token,
        context_texts=ctx_list,
        structured_box_norm=_normalize_box(structured_box_norm),
        visual_box_norm=_normalize_box(visual_box_norm),
        resources=tuple(norm_resources),
        trace_id=trace_id,
        coordinate_space=coordinate_space,
    )


__all__ = [
    "CAPABILITY_MIN_SIDE_EFFECT",
    "EXTERNAL_CAPPED_SOURCES",
    "INTERNAL_TRUSTED_SOURCES",
    "OS_INPUT_CAPABILITY_PREFIXES",
    "VALID_SIDE_EFFECTS",
    "VALID_TRUST_LEVELS",
    "build_authorized_intent",
    "resolve_side_effect",
    "resolve_trust_level",
]
