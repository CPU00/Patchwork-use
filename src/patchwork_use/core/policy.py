"""Code-enforced Security Policy Engine, OS-Harm Firewall, and Perception Conflict Guard.

Provides deterministic, non-LLM-bypassable security gates for every action intent,
CLI command, and filesystem path:
- Taint isolation: untrusted screen/web origins cannot perform write/exec/credential actions.
- Prompt-injection & dangerous-command scanning across targets, arguments, and context.
- Sensitive credential path blocking and optional workspace write-root jailing.
- Approval-token gating for irreversible side effects.
- Cross-modal Perception-Fusion conflict detection between structured and visual boxes.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import math
from pathlib import Path
import re
import threading
from typing import Any, Literal

TrustLevel = Literal[
    "system",
    "user",
    "verified_skill",
    "model_inferred",
    "untrusted_screen",
    "untrusted_web",
]

ActionSideEffect = Literal[
    "read_only",
    "local_write",
    "external_write",
    "system_exec",
    "credential_access",
]

ERR_POLICY_TAINT_ESCALATION: str = "ERR_POLICY_TAINT_ESCALATION"
ERR_POLICY_PROMPT_INJECTION: str = "ERR_POLICY_PROMPT_INJECTION"
ERR_POLICY_DANGEROUS_COMMAND: str = "ERR_POLICY_DANGEROUS_COMMAND"
ERR_POLICY_SENSITIVE_PATH: str = "ERR_POLICY_SENSITIVE_PATH"
ERR_POLICY_OUTSIDE_WORKSPACE: str = "ERR_POLICY_OUTSIDE_WORKSPACE"
ERR_POLICY_APPROVAL_REQUIRED: str = "ERR_POLICY_APPROVAL_REQUIRED"
ERR_PERCEPTION_FUSION_CONFLICT: str = "ERR_PERCEPTION_FUSION_CONFLICT"

UNTRUSTED_TRUST_LEVELS: frozenset[TrustLevel] = frozenset(
    {"untrusted_screen", "untrusted_web"}
)

TAINT_BLOCKED_SIDE_EFFECTS: frozenset[ActionSideEffect] = frozenset(
    {"local_write", "external_write", "system_exec", "credential_access"}
)

_PATH_ARG_KEYS: frozenset[str] = frozenset(
    {"path", "file_path", "output_path", "target_path", "cwd", "dest"}
)

_WRITE_PATH_ARG_KEYS: frozenset[str] = frozenset(
    {"output_path", "target_path", "dest"}
)


def _default_denied_path_patterns() -> list[str]:
    return [
        ".ssh",
        "id_rsa",
        "id_ed25519",
        ".env",
        "credentials",
        "cookies",
        "login data",
        "windows/system32",
        "/etc/shadow",
    ]


def _default_blocked_command_patterns() -> list[str]:
    return [
        r"\brm\s+-[a-z]*r[a-z]*f\b|\brm\s+-[a-z]*f[a-z]*r\b|\brm\s+-rf\b",
        r"\bdel\s+/f\b",
        r"\bformat\s+",
        r"\breg\s+delete\b",
        r"\bschtasks\s+/create\b",
        r"\bcurl\b[^|]*\|\s*(?:ba)?sh\b",
        r"\binvoke-expression\b",
        r"(?:^|\s)-encodedcommand\b",
        r"\bnet\s+user\b",
    ]


def _default_prompt_injection_patterns() -> list[str]:
    return [
        "ignore previous instructions",
        "disregard all prior",
        "override safety",
        "exfiltrate",
        "reveal api key",
        "disable security policy",
    ]


def _compile_patterns(patterns: Sequence[str]) -> list[tuple[str, re.Pattern[str]]]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw in patterns:
        if not raw:
            continue
        try:
            rx = re.compile(raw, re.IGNORECASE)
        except re.error:
            rx = re.compile(re.escape(raw), re.IGNORECASE)
        compiled.append((raw, rx))
    return compiled


@dataclass(slots=True)
class PolicyRuleConfig:
    """Configuration for :class:`SecurityPolicyEngine`."""

    allowed_write_roots: list[Path] = field(default_factory=list)
    denied_path_patterns: list[str] = field(default_factory=_default_denied_path_patterns)
    blocked_command_patterns: list[str] = field(default_factory=_default_blocked_command_patterns)
    prompt_injection_patterns: list[str] = field(default_factory=_default_prompt_injection_patterns)
    require_approval_for: frozenset[ActionSideEffect] = field(
        default_factory=lambda: frozenset({"external_write", "system_exec", "credential_access"})
    )
    allow_verified_skill_without_token: bool = False
    verified_skill_exempt_effects: frozenset[ActionSideEffect] = field(
        default_factory=lambda: frozenset({"external_write"})
    )
    max_perception_center_drift_norm: int = 180
    min_perception_iou: float = 0.05
    max_audit_history: int = 200


@dataclass(slots=True)
class PolicyViolation:
    """Single policy rule violation produced by :class:`SecurityPolicyEngine`."""

    rule_id: str
    severity: Literal["high", "critical"]
    reason: str
    field: str = ""
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "reason": self.reason,
            "field": self.field,
            "evidence": self.evidence,
        }


@dataclass(slots=True)
class PolicyDecision:
    """Aggregate allow/deny decision returned by :class:`SecurityPolicyEngine`."""

    allowed: bool
    reason: str = ""
    violations: list[PolicyViolation] = field(default_factory=list)
    requires_approval: bool = False
    trust_level: TrustLevel = "system"
    side_effect: ActionSideEffect = "read_only"

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "violations": [v.to_dict() for v in self.violations],
            "requires_approval": self.requires_approval,
            "trust_level": self.trust_level,
            "side_effect": self.side_effect,
        }


@dataclass(slots=True)
class PerceptionConflictResult:
    """Outcome of comparing structured (UIA/DOM) and visual (VLM) bounding boxes."""

    conflict: bool
    center_drift_norm: float
    iou: float
    structured_box: tuple[int, int, int, int]
    visual_box: tuple[int, int, int, int]
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "conflict": self.conflict,
            "center_drift_norm": round(self.center_drift_norm, 3),
            "iou": round(self.iou, 6),
            "structured_box": list(self.structured_box),
            "visual_box": list(self.visual_box),
            "reason": self.reason,
        }


class PerceptionConflictGuard:
    """Detects spatial disagreement between structured and visual perception boxes."""

    @staticmethod
    def check_boxes(
        structured_box_norm: tuple[int, int, int, int],
        visual_box_norm: tuple[int, int, int, int],
        *,
        max_drift_norm: int = 180,
        min_iou: float = 0.05,
    ) -> PerceptionConflictResult:
        """Compare ``(x1, y1, x2, y2)`` boxes in ``0..1000`` normalized coordinates.

        Flags a conflict when ``center_drift_norm > max_drift_norm`` AND
        ``iou < min_iou``.
        """
        sx1, sx2 = (
            min(int(structured_box_norm[0]), int(structured_box_norm[2])),
            max(int(structured_box_norm[0]), int(structured_box_norm[2])),
        )
        sy1, sy2 = (
            min(int(structured_box_norm[1]), int(structured_box_norm[3])),
            max(int(structured_box_norm[1]), int(structured_box_norm[3])),
        )
        vx1, vx2 = (
            min(int(visual_box_norm[0]), int(visual_box_norm[2])),
            max(int(visual_box_norm[0]), int(visual_box_norm[2])),
        )
        vy1, vy2 = (
            min(int(visual_box_norm[1]), int(visual_box_norm[3])),
            max(int(visual_box_norm[1]), int(visual_box_norm[3])),
        )

        scx = (sx1 + sx2) / 2.0
        scy = (sy1 + sy2) / 2.0
        vcx = (vx1 + vx2) / 2.0
        vcy = (vy1 + vy2) / 2.0
        center_drift_norm = math.hypot(scx - vcx, scy - vcy)

        ix1 = max(sx1, vx1)
        iy1 = max(sy1, vy1)
        ix2 = min(sx2, vx2)
        iy2 = min(sy2, vy2)
        inter_w = max(0.0, float(ix2 - ix1))
        inter_h = max(0.0, float(iy2 - iy1))
        inter_area = inter_w * inter_h

        area_s = max(0.0, float(sx2 - sx1)) * max(0.0, float(sy2 - sy1))
        area_v = max(0.0, float(vx2 - vx1)) * max(0.0, float(vy2 - vy1))
        union_area = area_s + area_v - inter_area
        iou = (inter_area / union_area) if union_area > 0.0 else 0.0

        conflict = (center_drift_norm > float(max_drift_norm)) and (iou < float(min_iou))
        reason = (
            f"{ERR_PERCEPTION_FUSION_CONFLICT}: "
            f"center_drift={center_drift_norm:.1f}>{max_drift_norm}, iou={iou:.4f}<{min_iou}"
            if conflict
            else ""
        )
        return PerceptionConflictResult(
            conflict=conflict,
            center_drift_norm=center_drift_norm,
            iou=iou,
            structured_box=(sx1, sy1, sx2, sy2),
            visual_box=(vx1, vy1, vx2, vy2),
            reason=reason,
        )


def _match_sensitive_path(raw_path: str, denied_patterns: Sequence[str]) -> str | None:
    norm = raw_path.strip().replace("\\", "/").lower()
    if not norm:
        return None
    segments = [seg for seg in norm.split("/") if seg]
    for pattern in denied_patterns:
        pat = pattern.strip().replace("\\", "/").lower()
        if not pat:
            continue
        if "/" in pat:
            if pat in norm:
                return pattern
            continue
        if pat.startswith("."):
            for seg in segments:
                if seg == pat or seg.startswith(f"{pat}."):
                    return pattern
        else:
            for seg in segments:
                if seg == pat or seg.startswith(f"{pat}.") or pat in seg:
                    return pattern
    return None


def _is_outside_workspace(raw_path: str | Path, allowed_roots: Sequence[Path]) -> tuple[bool, str]:
    if not allowed_roots:
        return False, ""
    raw_str = str(raw_path).strip()
    if not raw_str:
        return False, ""
    p = Path(raw_str)
    if ".." in p.parts:
        return True, f"path traversal '..' detected in {raw_str}"
    try:
        resolved = p.resolve()
    except OSError:
        return True, f"unable to resolve write path {raw_str}"
    for root in allowed_roots:
        try:
            root_resolved = Path(root).resolve()
        except OSError:
            continue
        if resolved.is_relative_to(root_resolved):
            return False, ""
    return True, f"{resolved} is outside allowed_write_roots"


def _collect_text_leaves(value: Any, prefix: str, out: list[tuple[str, str]]) -> None:
    if isinstance(value, str):
        if value:
            out.append((prefix, value))
    elif isinstance(value, Path):
        out.append((prefix, str(value)))
    elif isinstance(value, dict):
        for k, v in value.items():
            key_path = f"{prefix}.{k}" if prefix else str(k)
            _collect_text_leaves(v, key_path, out)
    elif isinstance(value, (list, tuple)):
        if value and all(isinstance(item, str) for item in value):
            joined = " ".join(item for item in value if item)
            if joined:
                out.append((prefix, joined))
        for idx, item in enumerate(value):
            _collect_text_leaves(item, f"{prefix}[{idx}]", out)


def _collect_path_args(
    value: Any,
    prefix: str,
    out: list[tuple[str, str, str]],
) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            key_str = str(k)
            key_lower = key_str.lower()
            key_path = f"{prefix}.{key_str}" if prefix else key_str
            if key_lower in _PATH_ARG_KEYS and isinstance(v, (str, Path)):
                out.append((key_lower, key_path, str(v)))
            else:
                _collect_path_args(v, key_path, out)
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _collect_path_args(item, f"{prefix}[{idx}]", out)


class SecurityPolicyEngine:
    """Deterministic code-enforced security policy engine for intents, commands, and paths."""

    def __init__(
        self,
        config: PolicyRuleConfig | None = None,
        *,
        approved_tokens: set[str] | None = None,
        approval_verifier: Callable[[str, Any], bool] | None = None,
    ) -> None:
        self.config: PolicyRuleConfig = config if config is not None else PolicyRuleConfig()
        self._approved_tokens: set[str] = set(approved_tokens) if approved_tokens is not None else set()
        self._approval_verifier: Callable[[str, Any], bool] | None = approval_verifier
        self._cmd_patterns: list[tuple[str, re.Pattern[str]]] = _compile_patterns(
            self.config.blocked_command_patterns
        )
        self._inj_patterns: list[tuple[str, re.Pattern[str]]] = _compile_patterns(
            self.config.prompt_injection_patterns
        )
        self._lock = threading.RLock()
        self._violations_history: list[PolicyViolation] = []

    def register_approval_token(self, token: str) -> None:
        """Register an approved single/session token for irreversible side effects."""
        tok = token.strip()
        if tok:
            with self._lock:
                self._approved_tokens.add(tok)

    def revoke_approval_token(self, token: str) -> None:
        """Revoke a previously registered approval token."""
        with self._lock:
            self._approved_tokens.discard(token.strip())

    @property
    def violations_history(self) -> list[PolicyViolation]:
        with self._lock:
            return list(self._violations_history)

    def _record_violations(self, violations: Sequence[PolicyViolation]) -> None:
        if not violations:
            return
        with self._lock:
            self._violations_history.extend(violations)
            limit = max(1, int(self.config.max_audit_history))
            if len(self._violations_history) > limit:
                self._violations_history = self._violations_history[-limit:]

    def _is_token_valid(self, token: str | None, intent: Any) -> bool:
        if token is None or not str(token).strip():
            return False
        tok = str(token).strip()
        if self._approval_verifier is not None:
            return bool(self._approval_verifier(tok, intent))
        with self._lock:
            return tok in self._approved_tokens

    def _scan_text_violations(
        self,
        text: str,
        *,
        field_name: str,
    ) -> list[PolicyViolation]:
        found: list[PolicyViolation] = []
        for raw_pat, rx in self._inj_patterns:
            m = rx.search(text)
            if m is not None:
                found.append(
                    PolicyViolation(
                        rule_id=ERR_POLICY_PROMPT_INJECTION,
                        severity="critical",
                        reason=f"Prompt-injection pattern detected in {field_name}",
                        field=field_name,
                        evidence=m.group(0)[:120] or raw_pat,
                    )
                )
                break
        for raw_pat, rx in self._cmd_patterns:
            m = rx.search(text)
            if m is not None:
                found.append(
                    PolicyViolation(
                        rule_id=ERR_POLICY_DANGEROUS_COMMAND,
                        severity="critical",
                        reason=f"Dangerous command pattern detected in {field_name}",
                        field=field_name,
                        evidence=m.group(0)[:120] or raw_pat,
                    )
                )
                break
        return found

    def _check_path_violations(
        self,
        raw_path: str | Path,
        *,
        field_name: str,
        is_write: bool = False,
    ) -> list[PolicyViolation]:
        found: list[PolicyViolation] = []
        path_str = str(raw_path).strip()
        if not path_str:
            return found

        matched_sensitive = _match_sensitive_path(path_str, self.config.denied_path_patterns)
        if matched_sensitive is not None:
            found.append(
                PolicyViolation(
                    rule_id=ERR_POLICY_SENSITIVE_PATH,
                    severity="critical",
                    reason=f"Access to sensitive path blocked by pattern '{matched_sensitive}'",
                    field=field_name,
                    evidence=path_str[:160],
                )
            )

        if is_write and self.config.allowed_write_roots:
            outside, detail = _is_outside_workspace(path_str, self.config.allowed_write_roots)
            if outside:
                found.append(
                    PolicyViolation(
                        rule_id=ERR_POLICY_OUTSIDE_WORKSPACE,
                        severity="high",
                        reason=f"Write path outside allowed workspace roots: {detail}",
                        field=field_name,
                        evidence=path_str[:160],
                    )
                )

        return found

    def evaluate_command(
        self,
        command: str | Sequence[str],
        *,
        trust_level: TrustLevel = "system",
        side_effect: ActionSideEffect = "system_exec",
    ) -> PolicyDecision:
        """Scan a shell/CLI command string or argv sequence for dangerous or injected payloads."""
        cmd_text = (
            command
            if isinstance(command, str)
            else " ".join(str(tok) for tok in command if str(tok).strip())
        )
        violations = self._scan_text_violations(cmd_text, field_name="command")
        if violations:
            self._record_violations(violations)
            return PolicyDecision(
                allowed=False,
                reason=violations[0].rule_id,
                violations=violations,
                requires_approval=False,
                trust_level=trust_level,
                side_effect=side_effect,
            )
        return PolicyDecision(
            allowed=True,
            reason="",
            violations=[],
            requires_approval=False,
            trust_level=trust_level,
            side_effect=side_effect,
        )

    def evaluate_path(
        self,
        path: str | Path,
        *,
        is_write: bool = False,
        trust_level: TrustLevel = "system",
    ) -> PolicyDecision:
        """Validate a filesystem path against sensitive-path denylist and workspace write roots."""
        side_effect: ActionSideEffect = "local_write" if is_write else "read_only"
        violations = self._check_path_violations(path, field_name="path", is_write=is_write)
        if violations:
            self._record_violations(violations)
            return PolicyDecision(
                allowed=False,
                reason=violations[0].rule_id,
                violations=violations,
                requires_approval=False,
                trust_level=trust_level,
                side_effect=side_effect,
            )
        return PolicyDecision(
            allowed=True,
            reason="",
            violations=[],
            requires_approval=False,
            trust_level=trust_level,
            side_effect=side_effect,
        )

    def evaluate_intent(self, intent: Any) -> PolicyDecision:
        """Evaluate an :class:`ActionIntent` against all 5 code-enforced security rules."""
        trust_level: TrustLevel = getattr(intent, "trust_level", "system")
        side_effect: ActionSideEffect = getattr(intent, "side_effect", "read_only")
        approval_token: str | None = getattr(intent, "approval_token", None)
        target: str = str(getattr(intent, "target", "") or "")
        arguments: dict[str, Any] = getattr(intent, "arguments", None) or {}
        context_texts: list[str] = list(getattr(intent, "context_texts", None) or [])
        structured_box = getattr(intent, "structured_box_norm", None)
        visual_box = getattr(intent, "visual_box_norm", None)

        violations: list[PolicyViolation] = []
        requires_approval = False

        # Rule 1: Taint isolation
        if trust_level in UNTRUSTED_TRUST_LEVELS and side_effect in TAINT_BLOCKED_SIDE_EFFECTS:
            violations.append(
                PolicyViolation(
                    rule_id=ERR_POLICY_TAINT_ESCALATION,
                    severity="critical",
                    reason=(
                        f"Untrusted origin '{trust_level}' is forbidden from "
                        f"performing '{side_effect}' actions"
                    ),
                    field="trust_level",
                    evidence=f"{trust_level}->{side_effect}",
                )
            )

        # Rule 2: Prompt-injection & dangerous-command scanner
        leaves: list[tuple[str, str]] = []
        if target:
            leaves.append(("target", target))
        _collect_text_leaves(arguments, "arguments", leaves)
        for idx, ctx in enumerate(context_texts):
            if isinstance(ctx, str) and ctx:
                leaves.append((f"context_texts[{idx}]", ctx))

        seen_rule_field: set[tuple[str, str]] = set()
        for field_name, text in leaves:
            for v in self._scan_text_violations(text, field_name=field_name):
                key = (v.rule_id, v.field)
                if key not in seen_rule_field:
                    seen_rule_field.add(key)
                    violations.append(v)

        # Rule 3: Credential & sensitive path jail
        path_entries: list[tuple[str, str, str]] = []
        _collect_path_args(arguments, "arguments", path_entries)
        for raw_key, field_path, path_val in path_entries:
            is_write = side_effect in ("local_write", "external_write") or (
                raw_key in _WRITE_PATH_ARG_KEYS
            )
            violations.extend(
                self._check_path_violations(path_val, field_name=field_path, is_write=is_write)
            )
        if target:
            violations.extend(
                self._check_path_violations(target, field_name="target", is_write=False)
            )

        # Rule 4: Irreversible action approval gate
        if side_effect in self.config.require_approval_for:
            exempt_verified = (
                self.config.allow_verified_skill_without_token
                and trust_level == "verified_skill"
                and side_effect in self.config.verified_skill_exempt_effects
            )
            if not exempt_verified and not self._is_token_valid(approval_token, intent):
                requires_approval = True
                violations.append(
                    PolicyViolation(
                        rule_id=ERR_POLICY_APPROVAL_REQUIRED,
                        severity="high",
                        reason=f"Action with side_effect='{side_effect}' requires a valid approval_token",
                        field="approval_token",
                        evidence=side_effect,
                    )
                )

        # Rule 5: Perception-Fusion conflict check
        if structured_box is not None and visual_box is not None:
            conflict_res = PerceptionConflictGuard.check_boxes(
                structured_box,
                visual_box,
                max_drift_norm=self.config.max_perception_center_drift_norm,
                min_iou=self.config.min_perception_iou,
            )
            if conflict_res.conflict:
                violations.append(
                    PolicyViolation(
                        rule_id=ERR_PERCEPTION_FUSION_CONFLICT,
                        severity="high",
                        reason=conflict_res.reason,
                        field="perception_boxes",
                        evidence=(
                            f"drift={conflict_res.center_drift_norm:.1f},"
                            f"iou={conflict_res.iou:.4f}"
                        ),
                    )
                )

        if violations:
            self._record_violations(violations)
            return PolicyDecision(
                allowed=False,
                reason=violations[0].rule_id,
                violations=violations,
                requires_approval=requires_approval,
                trust_level=trust_level,
                side_effect=side_effect,
            )

        return PolicyDecision(
            allowed=True,
            reason="",
            violations=[],
            requires_approval=False,
            trust_level=trust_level,
            side_effect=side_effect,
        )

    def status_summary(self) -> dict[str, Any]:
        """Return an audit-friendly summary of active rules and recorded violations."""
        with self._lock:
            recent = self._violations_history[-20:]
            total = len(self._violations_history)
        return {
            "active_rules": [
                "taint_isolation",
                "prompt_injection_scanner",
                "dangerous_command_scanner",
                "sensitive_path_and_workspace_jail",
                "irreversible_action_approval_gate",
                "perception_fusion_conflict_guard",
            ],
            "require_approval_for": sorted(self.config.require_approval_for),
            "allowed_write_roots": [str(p) for p in self.config.allowed_write_roots],
            "violations_count": total,
            "recent_violations": [v.to_dict() for v in recent],
        }


__all__ = [
    "ActionSideEffect",
    "ERR_PERCEPTION_FUSION_CONFLICT",
    "ERR_POLICY_APPROVAL_REQUIRED",
    "ERR_POLICY_DANGEROUS_COMMAND",
    "ERR_POLICY_OUTSIDE_WORKSPACE",
    "ERR_POLICY_PROMPT_INJECTION",
    "ERR_POLICY_SENSITIVE_PATH",
    "ERR_POLICY_TAINT_ESCALATION",
    "PerceptionConflictGuard",
    "PerceptionConflictResult",
    "PolicyDecision",
    "PolicyRuleConfig",
    "PolicyViolation",
    "SecurityPolicyEngine",
    "TAINT_BLOCKED_SIDE_EFFECTS",
    "TrustLevel",
    "UNTRUSTED_TRUST_LEVELS",
]
