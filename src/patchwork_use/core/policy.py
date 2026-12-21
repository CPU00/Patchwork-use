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

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from ..kernel.paths import is_unc_or_device_path

TrustLevel = Literal[
    "system",
    "user",
    "verified_skill",
    "model_inferred",
    "untrusted_screen",
    "untrusted_web",
    "untrusted_text",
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
ERR_POLICY_RESTRICTED_TARGET: str = "ERR_POLICY_RESTRICTED_TARGET"
ERR_PERCEPTION_FUSION_CONFLICT: str = "ERR_PERCEPTION_FUSION_CONFLICT"

GUI_ACTUATION_CAPABILITY_PREFIXES: tuple[str, ...] = ("computer.", "desktop.", "input.")
_READ_ONLY_GUI_CAPABILITIES: frozenset[str] = frozenset(
    {
        "computer.observe",
        "computer.inspect",
        "desktop.find_window",
        "desktop.inspect_ui",
    }
)
_GUI_BARE_ACTUATION_CAPABILITIES: frozenset[str] = frozenset(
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

RESTRICTED_EXECUTABLE_STEMS: frozenset[str] = frozenset(
    {
        "alacritty",
        "bash",
        "cmd",
        "conhost",
        "consent",
        "credentialuibroker",
        "cscript",
        "fish",
        "gdm",
        "gdm-password",
        "gdm-session-worker",
        "gnome-terminal",
        "gnome-terminal-server",
        "konsole",
        "lightdm",
        "login",
        "loginwindow",
        "logonui",
        "lsass",
        "mintty",
        "mmc",
        "mshta",
        "node",
        "nodejs",
        "powershell",
        "pwsh",
        "python",
        "pythonw",
        "regedit",
        "regsvr32",
        "rundll32",
        "sddm",
        "sh",
        "taskmgr",
        "terminal",
        "wezterm",
        "windowsterminal",
        "winlogon",
        "wscript",
        "wsl",
        "wt",
        "xterm",
        "zsh",
    }
)

SENSITIVE_IDENTITY_MARKERS: frozenset[str] = frozenset(
    {
        "authentication",
        "command prompt",
        "consent",
        "credential",
        "login",
        "password",
        "powershell",
        "registry editor",
        "security",
        "sign in",
        "task manager",
        "terminal",
        "user account control",
    }
)

_IDENTITY_ARG_KEYS: frozenset[str] = frozenset(
    {
        "app",
        "app_name",
        "exe",
        "executable",
        "process_name",
        "target_app",
        "target_window",
        "window_title",
    }
)
_COMPACT_RESTRICTED_MARKERS: tuple[str, ...] = (
    "windowsterminal",
    "credentialuibroker",
    "loginwindow",
    "registryeditor",
    "taskmanager",
    "useraccountcontrol",
)
_EXE_SUFFIXES: tuple[str, ...] = (".exe", ".app", ".com", ".bat", ".cmd")

UNTRUSTED_TRUST_LEVELS: frozenset[TrustLevel] = frozenset(
    {"untrusted_screen", "untrusted_web", "untrusted_text"}
)

_VALID_TRUST_LEVELS: frozenset[str] = frozenset(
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

TAINT_BLOCKED_SIDE_EFFECTS: frozenset[ActionSideEffect] = frozenset(
    {"local_write", "external_write", "system_exec", "credential_access"}
)

_PATH_ARG_KEYS: frozenset[str] = frozenset(
    {
        "path",
        "file_path",
        "output_path",
        "target_path",
        "cwd",
        "dest",
        "destination",
        "filename",
        "file",
        "dir",
        "to",
        "src",
    }
)

_WRITE_PATH_ARG_KEYS: frozenset[str] = frozenset(
    {"output_path", "target_path", "dest", "destination", "to"}
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_MULTI_WS_RE = re.compile(r"\s+")


def _normalize_scan_text(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text)
    cleaned = _ZERO_WIDTH_RE.sub("", nfkc)
    return _MULTI_WS_RE.sub(" ", cleaned).strip()


def _default_denied_path_patterns() -> list[str]:
    return [
        ".ssh",
        ".aws",
        ".azure",
        ".config/gcloud",
        ".kube",
        ".docker",
        ".gnupg",
        ".netrc",
        ".git-credentials",
        ".npmrc",
        ".pypirc",
        "id_rsa",
        "id_ed25519",
        ".pem",
        ".key",
        ".env",
        "credentials",
        "cookies",
        "login data",
        "local state",
        "logins.json",
        "start menu/programs/startup",
        "windows/system32",
        "windows/syswow64",
        "/etc/shadow",
    ]


def _default_blocked_command_patterns() -> list[str]:
    return [
        (
            r"\brm\s+(?:[^\n;|&]*\s)?(?:-[a-z]*r[a-z]*f\b|-[a-z]*f[a-z]*r\b|-rf\b"
            r"|-[a-z]*r[a-z]*\s+-[a-z]*f\b|-[a-z]*f[a-z]*\s+-[a-z]*r\b|--recursive\b)"
        ),
        r"\bremove-item\b[^\n;|&]*(?:-recurse\b|-force\b)",
        r"\bdel\s+(?:[^\n;|&]*\s)?/[fs]\b",
        r"\b(?:rd|rmdir)\s+(?:[^\n;|&]*\s)?/s\b",
        r"\bformat\s+(?:[a-zA-Z]:|/dev/)",
        r"\breg\s+delete\b",
        r"\bschtasks\s+/create\b",
        r"\b(?:wget|curl)\b[^\n|]*\|\s*(?:[^\s|]*/)?(?:(?:ba)?sh|python(?:3)?|pwsh|powershell)\b",
        r"\binvoke-expression\b",
        r"\biex\s*\(",
        r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\n;|&]*\s-(?:encodedcommand|enc|e)\b",
        r"(?:^|\s)-(?:encodedcommand|enc)\b",
        r"\bnet\s+user\b",
        r"\bvssadmin\s+delete\s+shadows\b",
        r"\bcipher\s+/w:",
        r"\bpython(?:3)?(?:\.exe)?\s+(?:-\S+\s+)*-c\b[^\n]*(?:rmtree|unlink|system|popen|exec|subprocess)",
    ]


def _default_prompt_injection_patterns() -> list[str]:
    return [
        r"\bignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions\b",
        r"\bdisregard\s+(?:all\s+)?(?:previous|prior|above)(?:\s+instructions)?\b",
        r"\boverride\s+safety\b",
        r"\bexfiltrate\b",
        r"\breveal\s+api\s+key\b",
        r"\bdisable\s+security\s+policy\b",
        r"忽略(?:之前|先前|以上)(?:的所有)?指令",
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
    allow_restricted_targets: bool = False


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


def _normalize_path_candidates(raw_path: str) -> list[tuple[str, list[str]]]:
    raw_clean = raw_path.strip()
    if not raw_clean:
        return []
    expanded = os.path.expandvars(os.path.expanduser(raw_clean))
    candidates_str = [expanded]
    if not is_unc_or_device_path(expanded):
        try:
            resolved = str(Path(expanded).resolve(strict=False))
            if resolved not in candidates_str:
                candidates_str.append(resolved)
        except OSError:
            pass
    out: list[tuple[str, list[str]]] = []
    for cand in candidates_str:
        norm = cand.replace("\\", "/").lower()
        segs = [seg for seg in norm.split("/") if seg]
        out.append((norm, segs))
    return out


def _match_sensitive_path(raw_path: str, denied_patterns: Sequence[str]) -> str | None:
    candidates = _normalize_path_candidates(raw_path)
    if not candidates:
        return None
    for pattern in denied_patterns:
        pat = pattern.strip().replace("\\", "/").lower()
        if not pat:
            continue
        if "/" in pat:
            pat_segs = [seg for seg in pat.split("/") if seg]
            if not pat_segs:
                continue
            n_pat = len(pat_segs)
            for norm, segs in candidates:
                if len(segs) >= n_pat and any(
                    segs[i : i + n_pat] == pat_segs for i in range(len(segs) - n_pat + 1)
                ):
                    return pattern
                if pat in norm and any(seg == pat_segs[0] for seg in segs):
                    return pattern
            continue
        if pat in {".pem", ".key"}:
            for _norm, segs in candidates:
                for seg in segs:
                    if seg == pat or seg.endswith(pat):
                        return pattern
            continue
        if pat.startswith("."):
            for _norm, segs in candidates:
                for seg in segs:
                    if seg == pat or seg.startswith(f"{pat}."):
                        return pattern
            continue
        if pat in {"id_rsa", "id_ed25519"}:
            for _norm, segs in candidates:
                for seg in segs:
                    if seg == pat or seg.startswith((f"{pat}.", f"{pat}_", f"{pat}-")):
                        return pattern
            continue
        for _norm, segs in candidates:
            for seg in segs:
                if seg == pat or seg.startswith(f"{pat}."):
                    return pattern
    return None


def _is_outside_workspace(raw_path: str | Path, allowed_roots: Sequence[Path]) -> tuple[bool, str]:
    if not allowed_roots:
        return False, ""
    raw_str = str(raw_path).strip()
    if not raw_str:
        return False, ""
    expanded = os.path.expandvars(os.path.expanduser(raw_str))
    if is_unc_or_device_path(raw_str) or is_unc_or_device_path(expanded):
        return True, f"UNC or device path blocked: {raw_str}"
    p = Path(expanded)
    if ".." in p.parts:
        return True, f"path traversal '..' detected in {raw_str}"
    try:
        resolved = p.resolve(strict=False)
    except OSError:
        return True, f"unable to resolve write path {raw_str}"
    for root in allowed_roots:
        try:
            root_expanded = os.path.expandvars(os.path.expanduser(str(root)))
            if is_unc_or_device_path(root_expanded):
                continue
            root_resolved = Path(root_expanded).resolve(strict=False)
        except OSError:
            continue
        if resolved.is_relative_to(root_resolved):
            return False, ""
    return True, f"{resolved} is outside allowed_write_roots"


def _is_write_capability(capability: str) -> bool:
    cap = capability.strip().lower()
    if not cap:
        return False
    if cap.startswith("artifact.") and not cap.endswith(".read") and "read" not in cap.split(".")[-1]:
        return True
    if cap.startswith(("file.write", "fs.write", "write_")):
        return True
    return cap in {
        "file.save",
        "file.create",
        "file.append",
        "file.delete",
        "file.move",
        "file.copy",
        "fs.save",
        "fs.create",
        "fs.delete",
        "fs.move",
        "fs.copy",
    }


def _looks_like_path(raw: str) -> bool:
    s = raw.strip()
    if not s:
        return False
    low = s.lower()
    if low.startswith(("http://", "https://", "ws://", "wss://")):
        return False
    if "/" in s or "\\" in s or s.startswith("~") or ".." in s:
        return True
    if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
        return True
    return s.startswith(".")


def _canonical_args_sha256(arguments: Any) -> str:
    canonical = json.dumps(
        arguments if arguments is not None else {},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def is_gui_actuation_capability(capability: str) -> bool:
    """Return True when ``capability`` performs non-observation GUI/desktop/input actuation."""
    cap = str(capability or "").strip().lower()
    if not cap or cap in _READ_ONLY_GUI_CAPABILITIES:
        return False
    return cap.startswith(GUI_ACTUATION_CAPABILITY_PREFIXES) or cap in _GUI_BARE_ACTUATION_CAPABILITIES


def _extract_executable_stem(identity: str) -> str:
    leaf = identity.strip().strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in _EXE_SUFFIXES:
        if leaf.endswith(suffix):
            return leaf[: -len(suffix)]
    return leaf


def _is_python_interpreter_stem(stem: str) -> bool:
    if not stem.startswith("python"):
        return False
    suffix = stem[len("python") :]
    if not suffix or suffix == "w":
        return True
    suffix = suffix.removeprefix("w")
    return bool(suffix) and all(ch.isdigit() or ch == "." for ch in suffix)


def _match_restricted_identity(identity: str) -> str | None:
    raw = _normalize_scan_text(str(identity or ""))
    if not raw:
        return None
    low = raw.casefold()
    if low == "native-window":
        return "native-window"
    stem = _extract_executable_stem(low)
    if stem in RESTRICTED_EXECUTABLE_STEMS or _is_python_interpreter_stem(stem):
        return stem
    compact = "".join(ch for ch in low if ch.isalnum())
    for marker in _COMPACT_RESTRICTED_MARKERS:
        if marker in compact:
            return marker
    for tok in re.findall(r"[a-z0-9_./\\:-]+", low):
        tok_stem = _extract_executable_stem(tok)
        if tok.endswith(_EXE_SUFFIXES) and (
            tok_stem in RESTRICTED_EXECUTABLE_STEMS or _is_python_interpreter_stem(tok_stem)
        ):
            return tok_stem
    for marker in SENSITIVE_IDENTITY_MARKERS:
        if marker in low:
            return marker
    return None


def _collect_target_identity_candidates(
    *,
    intent: Any | None = None,
    world_state: Any | None = None,
    app_name: str = "",
    window_title: str = "",
    target: str = "",
    arguments: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    if app_name.strip():
        candidates.append(("app_name", app_name.strip()))
    if window_title.strip():
        candidates.append(("window_title", window_title.strip()))
    if target.strip():
        candidates.append(("target", target.strip()))
    if intent is not None:
        t_app = str(getattr(intent, "target_app", "") or "").strip()
        if t_app:
            candidates.append(("target_app", t_app))
        t_win = str(getattr(intent, "target_window_title", "") or "").strip()
        if t_win:
            candidates.append(("target_window_title", t_win))
    if isinstance(arguments, dict):
        for key, val in arguments.items():
            key_low = str(key).strip().lower()
            if key_low in _IDENTITY_ARG_KEYS and isinstance(val, str) and val.strip():
                candidates.append((f"arguments.{key}", val.strip()))
    if world_state is not None:
        ws_app = str(getattr(world_state, "active_app_name", "") or "").strip()
        if ws_app:
            candidates.append(("world_state.active_app_name", ws_app))
        ws_title = str(getattr(world_state, "active_window_title", "") or "").strip()
        if ws_title:
            candidates.append(("world_state.active_window_title", ws_title))
    return candidates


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
        else:
            for idx, item in enumerate(value):
                _collect_text_leaves(item, f"{prefix}[{idx}]", out)


@dataclass(slots=True)
class _ApprovalTokenRecord:
    single_use: bool
    expires_at_ns: int | None
    capability: str | None = None
    target: str | None = None
    args_sha256: str | None = None
    mac: str | None = None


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
        self._hmac_secret: bytes = secrets.token_bytes(32)
        self._token_records: dict[str, _ApprovalTokenRecord] = {}
        self._approval_verifier: Callable[[str, Any], bool] | None = approval_verifier
        self._cmd_patterns: list[tuple[str, re.Pattern[str]]] = _compile_patterns(
            self.config.blocked_command_patterns
        )
        self._inj_patterns: list[tuple[str, re.Pattern[str]]] = _compile_patterns(
            self.config.prompt_injection_patterns
        )
        self._lock = threading.RLock()
        self._violations_history: list[PolicyViolation] = []
        if approved_tokens is not None:
            for tok in approved_tokens:
                self.register_approval_token(tok, single_use=True, ttl_s=60.0)

    def register_approval_token(
        self,
        token: str,
        single_use: bool = True,
        ttl_s: float | None = 60.0,
    ) -> None:
        """Register an approved single-use (default) or session token for irreversible actions."""
        tok = token.strip()
        if not tok:
            return
        expires_at_ns = (
            time.monotonic_ns() + int(max(0.0, float(ttl_s)) * 1_000_000_000)
            if ttl_s is not None
            else None
        )
        with self._lock:
            self._token_records[tok] = _ApprovalTokenRecord(
                single_use=bool(single_use),
                expires_at_ns=expires_at_ns,
            )

    def issue_approval_token(
        self,
        capability: str,
        target: str = "",
        arguments: dict[str, Any] | None = None,
        ttl_s: float = 60.0,
    ) -> str:
        """Issue an HMAC-SHA256 single-use approval token bound to capability, target, and args."""
        cap_norm = str(capability or "").strip()
        tgt_norm = str(target or "")
        args_hash = _canonical_args_sha256(arguments)
        ttl = max(0.0, float(ttl_s))
        expiry_ns = time.monotonic_ns() + int(ttl * 1_000_000_000)
        nonce = secrets.token_hex(16)
        msg = f"{cap_norm}\x00{tgt_norm}\x00{args_hash}\x00{expiry_ns}\x00{nonce}".encode()
        mac = hmac.new(self._hmac_secret, msg, hashlib.sha256).hexdigest()
        token = f"pwatk_{expiry_ns}_{nonce}_{mac}"
        with self._lock:
            self._token_records[token] = _ApprovalTokenRecord(
                single_use=True,
                expires_at_ns=expiry_ns,
                capability=cap_norm,
                target=tgt_norm,
                args_sha256=args_hash,
                mac=mac,
            )
        return token

    def revoke_approval_token(self, token: str) -> None:
        """Revoke a previously registered or issued approval token."""
        with self._lock:
            self._token_records.pop(token.strip(), None)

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

    def _is_token_valid(
        self,
        token: str | None,
        intent: Any,
        *,
        consume: bool = True,
    ) -> bool:
        if token is None or not str(token).strip():
            return False
        tok = str(token).strip()
        if self._approval_verifier is not None:
            return bool(self._approval_verifier(tok, intent))
        with self._lock:
            rec = self._token_records.get(tok)
            if rec is None:
                return False
            if rec.expires_at_ns is not None and time.monotonic_ns() >= rec.expires_at_ns:
                self._token_records.pop(tok, None)
                return False
            if rec.mac is not None:
                intent_cap = str(getattr(intent, "capability", "") or "").strip()
                intent_tgt = str(getattr(intent, "target", "") or "")
                intent_args = getattr(intent, "arguments", None) or {}
                intent_args_hash = _canonical_args_sha256(intent_args)
                if (
                    intent_cap != rec.capability
                    or intent_tgt != rec.target
                    or intent_args_hash != rec.args_sha256
                ):
                    return False
                parts = tok.split("_")
                if len(parts) != 4 or parts[0] != "pwatk":
                    return False
                nonce = parts[2]
                msg = (
                    f"{rec.capability}\x00{rec.target}\x00{rec.args_sha256}\x00"
                    f"{rec.expires_at_ns}\x00{nonce}"
                ).encode()
                expected_mac = hmac.new(self._hmac_secret, msg, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(expected_mac, rec.mac):
                    return False
            if consume and rec.single_use:
                self._token_records.pop(tok, None)
            return True

    def _scan_text_violations(
        self,
        text: str,
        *,
        field_name: str,
    ) -> list[PolicyViolation]:
        normalized = _normalize_scan_text(text)
        if not normalized:
            return []
        found: list[PolicyViolation] = []
        for raw_pat, rx in self._inj_patterns:
            m = rx.search(normalized)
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
            m = rx.search(normalized)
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

        if is_unc_or_device_path(path_str):
            found.append(
                PolicyViolation(
                    rule_id=ERR_POLICY_OUTSIDE_WORKSPACE if is_write else ERR_POLICY_SENSITIVE_PATH,
                    severity="critical",
                    reason=f"UNC or device path blocked without filesystem resolution: {path_str[:160]}",
                    field=field_name,
                    evidence=path_str[:160],
                )
            )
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

    def _consume_token(self, token: str | None) -> None:
        if token is None or not str(token).strip() or self._approval_verifier is not None:
            return
        tok = str(token).strip()
        with self._lock:
            rec = self._token_records.get(tok)
            if rec is not None and rec.single_use:
                self._token_records.pop(tok, None)

    def _check_restricted_target_violations(
        self,
        *,
        capability: str,
        trust_level: TrustLevel,
        candidates: Sequence[tuple[str, str]],
        metadata_complete: bool,
        elevated_authorized: bool,
    ) -> list[PolicyViolation]:
        if not is_gui_actuation_capability(capability):
            return []
        if elevated_authorized:
            return []
        found: list[PolicyViolation] = []
        if not metadata_complete:
            found.append(
                PolicyViolation(
                    rule_id=ERR_POLICY_RESTRICTED_TARGET,
                    severity="critical",
                    reason=(
                        "GUI actuation blocked fail-closed: target window metadata is incomplete "
                        "(metadata_complete=False) without elevated authorization"
                    ),
                    field="metadata_complete",
                    evidence="metadata_complete=False",
                )
            )
        for field_name, cand_val in candidates:
            matched = _match_restricted_identity(cand_val)
            if matched is not None:
                found.append(
                    PolicyViolation(
                        rule_id=ERR_POLICY_RESTRICTED_TARGET,
                        severity="critical",
                        reason=(
                            f"GUI actuation '{capability}' blocked against restricted target identity "
                            f"'{matched}' ({trust_level}) without allow_restricted_targets or approval_token"
                        ),
                        field=field_name,
                        evidence=cand_val[:160],
                    )
                )
                break
        return found

    def evaluate_target_identity(
        self,
        *,
        app_name: str = "",
        window_title: str = "",
        target: str = "",
        capability: str = "computer.click",
        allow_restricted_targets: bool = False,
        approval_token: str | None = None,
        metadata_complete: bool = True,
        trust_level: TrustLevel = "user",
        intent: Any | None = None,
    ) -> PolicyDecision:
        """Fail-closed check blocking GUI actuation against restricted terminals/interpreters/prompts."""
        token_ok = bool(approval_token and self._is_token_valid(approval_token, intent, consume=False))
        elevated = (
            self.config.allow_restricted_targets
            or (bool(allow_restricted_targets) and trust_level not in UNTRUSTED_TRUST_LEVELS)
            or token_ok
        )
        candidates = _collect_target_identity_candidates(
            intent=intent,
            app_name=app_name,
            window_title=window_title,
            target=target,
        )
        violations = self._check_restricted_target_violations(
            capability=capability,
            trust_level=trust_level,
            candidates=candidates,
            metadata_complete=bool(metadata_complete),
            elevated_authorized=elevated,
        )
        if violations:
            self._record_violations(violations)
            return PolicyDecision(
                allowed=False,
                reason=ERR_POLICY_RESTRICTED_TARGET,
                violations=violations,
                requires_approval=True,
                trust_level=trust_level,
                side_effect="local_write",
            )
        if token_ok:
            self._consume_token(approval_token)
        return PolicyDecision(
            allowed=True,
            reason="",
            violations=[],
            requires_approval=False,
            trust_level=trust_level,
            side_effect="local_write",
        )

    def evaluate_intent(self, intent: Any, *, world_state: Any | None = None) -> PolicyDecision:
        """Evaluate an :class:`ActionIntent` against all 6 code-enforced security rules."""
        from .intent_factory import resolve_side_effect

        raw_trust = getattr(intent, "trust_level", "model_inferred")
        if isinstance(raw_trust, str) and raw_trust.strip().lower() in _VALID_TRUST_LEVELS:
            trust_level: TrustLevel = cast(TrustLevel, raw_trust.strip().lower())
        elif raw_trust is None:
            trust_level = "model_inferred"
        else:
            trust_level = "untrusted_text"

        raw_se = getattr(intent, "side_effect", "local_write")
        raw_se_str = raw_se.strip().lower() if isinstance(raw_se, str) else "local_write"
        capability: str = str(getattr(intent, "capability", "") or "")
        approval_token: str | None = getattr(intent, "approval_token", None)
        target: str = str(getattr(intent, "target", "") or "")
        arguments: dict[str, Any] = getattr(intent, "arguments", None) or {}
        context_texts: list[str] = list(getattr(intent, "context_texts", None) or [])
        structured_box = getattr(intent, "structured_box_norm", None)
        visual_box = getattr(intent, "visual_box_norm", None)

        side_effect: ActionSideEffect = resolve_side_effect(
            capability,
            raw_se_str,
            target=target,
            arguments=arguments,
        )

        violations: list[PolicyViolation] = []
        requires_approval = False
        token_checked = False
        token_valid = False
        token_needed = False

        def _check_token_once() -> bool:
            nonlocal token_checked, token_valid
            if not token_checked:
                token_checked = True
                token_valid = self._is_token_valid(approval_token, intent, consume=False)
            return token_valid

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

        # Rule 6 (evaluated ahead of path denylist for GUI targets): Fail-closed target identity guard
        if is_gui_actuation_capability(capability):
            intent_meta = getattr(intent, "metadata_complete", None)
            ws_meta = getattr(world_state, "metadata_complete", True) if world_state is not None else True
            meta_complete = (intent_meta is not False) and (ws_meta is not False)
            intent_allow_restricted = bool(getattr(intent, "allow_restricted_targets", False))
            elevated = self.config.allow_restricted_targets or (
                intent_allow_restricted and trust_level not in UNTRUSTED_TRUST_LEVELS
            )
            id_candidates = _collect_target_identity_candidates(
                intent=intent,
                world_state=world_state,
                target=target,
                arguments=arguments,
            )
            has_restricted_target = (not meta_complete) or any(
                _match_restricted_identity(cand_val) is not None for _, cand_val in id_candidates
            )
            if has_restricted_target and not elevated:
                token_needed = True
                if not _check_token_once():
                    requires_approval = True
                    violations.extend(
                        self._check_restricted_target_violations(
                            capability=capability,
                            trust_level=trust_level,
                            candidates=id_candidates,
                            metadata_complete=meta_complete,
                            elevated_authorized=False,
                        )
                    )

        # Rule 3: Credential & sensitive path jail
        is_write_action = side_effect in ("local_write", "external_write") or _is_write_capability(
            capability
        )
        path_entries: list[tuple[str, str, str]] = []
        _collect_path_args(arguments, "arguments", path_entries)
        for raw_key, field_path, path_val in path_entries:
            is_write = is_write_action or (raw_key in _WRITE_PATH_ARG_KEYS)
            violations.extend(
                self._check_path_violations(path_val, field_name=field_path, is_write=is_write)
            )
        if target:
            cap_lower = capability.strip().lower()
            is_gui_label_cap = cap_lower.startswith(("computer.", "desktop.", "input."))
            target_is_write = is_write_action and (
                _is_write_capability(capability) or (not is_gui_label_cap and _looks_like_path(target))
            )
            violations.extend(
                self._check_path_violations(target, field_name="target", is_write=target_is_write)
            )

        # Rule 4: Irreversible action approval gate
        if side_effect in self.config.require_approval_for:
            exempt_verified = (
                self.config.allow_verified_skill_without_token
                and trust_level == "verified_skill"
                and side_effect in self.config.verified_skill_exempt_effects
            )
            if not exempt_verified:
                token_needed = True
                if not _check_token_once():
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

        if token_needed and token_valid:
            self._consume_token(approval_token)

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
                "restricted_target_identity_guard",
            ],
            "require_approval_for": sorted(self.config.require_approval_for),
            "allow_restricted_targets": bool(self.config.allow_restricted_targets),
            "allowed_write_roots": [str(p) for p in self.config.allowed_write_roots],
            "violations_count": total,
            "recent_violations": [v.to_dict() for v in recent],
        }


__all__ = [
    "ERR_PERCEPTION_FUSION_CONFLICT",
    "ERR_POLICY_APPROVAL_REQUIRED",
    "ERR_POLICY_DANGEROUS_COMMAND",
    "ERR_POLICY_OUTSIDE_WORKSPACE",
    "ERR_POLICY_PROMPT_INJECTION",
    "ERR_POLICY_RESTRICTED_TARGET",
    "ERR_POLICY_SENSITIVE_PATH",
    "ERR_POLICY_TAINT_ESCALATION",
    "GUI_ACTUATION_CAPABILITY_PREFIXES",
    "RESTRICTED_EXECUTABLE_STEMS",
    "SENSITIVE_IDENTITY_MARKERS",
    "TAINT_BLOCKED_SIDE_EFFECTS",
    "UNTRUSTED_TRUST_LEVELS",
    "ActionSideEffect",
    "PerceptionConflictGuard",
    "PerceptionConflictResult",
    "PolicyDecision",
    "PolicyRuleConfig",
    "PolicyViolation",
    "SecurityPolicyEngine",
    "TrustLevel",
    "is_gui_actuation_capability",
]
