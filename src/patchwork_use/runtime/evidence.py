"""Multi-source EvidenceFusion and local ExpectationEvaluator for accurate verification."""

from __future__ import annotations

import ast
from collections.abc import Callable, Sequence
from pathlib import Path
import re
from typing import Any

from ..core.policy import PerceptionConflictGuard, PerceptionConflictResult
from ..kernel.paths import is_unc_or_device_path
from ..kernel.types import (
    Evidence,
    Expectation,
    ExpectationCheckResult,
    ObservationSnapshot,
    VerificationReport,
)
from ..kernel.world_model import WorldModel

_EXPR_RE = re.compile(r"^\s*([A-Za-z0-9_.:/\-]+)\s*(==|!=|>=|<=|>|<|contains|in)\s*(.+?)\s*$")
_FILE_ASSERT_RE = re.compile(r"^\s*file:(.+?)\s+(exists|nonempty)\s*$", re.IGNORECASE)
_CALL_ASSERT_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_.]*)\((.*)\)\s*$")
_DELTA_RE = re.compile(r"^\s*([+-])\s*(\d+(?:\.\d+)?)\s*$")


class EvidenceFusion:
    """Combines independent evidence sources with reliability weighting and conflict detection."""

    @staticmethod
    def fuse_numeric(
        evidences: Sequence[Evidence],
        *,
        rel_tol: float = 0.05,
        abs_tol: float = 1e-6,
    ) -> dict[str, Any]:
        numeric_items: list[tuple[float, float, Evidence]] = []
        for ev in evidences:
            if isinstance(ev.value, bool):
                continue
            if isinstance(ev.value, (int, float)):
                weight = max(1e-6, float(ev.reliability) * max(0.05, float(ev.confidence)))
                numeric_items.append((float(ev.value), weight, ev))
        if not numeric_items:
            return {"ok": False, "value": None, "confidence": 0.0, "conflict": False, "sources": []}

        total_w = sum(w for _, w, _ in numeric_items)
        fused_val = sum(v * w for v, w, _ in numeric_items) / total_w
        vals = [v for v, _, _ in numeric_items]
        spread = max(vals) - min(vals)
        scale = max(abs(fused_val), 1.0)
        conflict = len(numeric_items) > 1 and spread > max(abs_tol, rel_tol * scale)
        avg_conf = sum(ev.confidence * w for _, w, ev in numeric_items) / total_w
        if conflict:
            avg_conf = min(avg_conf, 0.45)

        return {
            "ok": not conflict,
            "value": fused_val,
            "confidence": round(max(0.0, min(1.0, avg_conf)), 4),
            "conflict": conflict,
            "spread": spread,
            "sources": [
                {
                    "source": ev.source,
                    "value": v,
                    "confidence": ev.confidence,
                    "reliability": ev.reliability,
                }
                for v, _, ev in numeric_items
            ],
        }

    @staticmethod
    def fuse_categorical(
        evidences: Sequence[Evidence],
        *,
        conflict_ratio: float = 0.35,
    ) -> dict[str, Any]:
        if not evidences:
            return {"ok": False, "value": None, "confidence": 0.0, "conflict": False, "sources": []}

        weights: dict[str, float] = {}
        raw_values: dict[str, Any] = {}
        total_w = 0.0
        for ev in evidences:
            key = repr(ev.value)
            w = max(1e-6, float(ev.reliability) * max(0.05, float(ev.confidence)))
            weights[key] = weights.get(key, 0.0) + w
            raw_values[key] = ev.value
            total_w += w

        ranked = sorted(weights.items(), key=lambda item: item[1], reverse=True)
        winner_key, winner_w = ranked[0]
        runner_w = ranked[1][1] if len(ranked) > 1 else 0.0
        conflict = len(ranked) > 1 and (runner_w / total_w) >= float(conflict_ratio)
        confidence = winner_w / total_w
        if conflict:
            confidence = min(confidence, 0.45)

        return {
            "ok": not conflict,
            "value": raw_values[winner_key],
            "confidence": round(max(0.0, min(1.0, confidence)), 4),
            "conflict": conflict,
            "sources": [
                {
                    "source": ev.source,
                    "value": ev.value,
                    "confidence": ev.confidence,
                    "reliability": ev.reliability,
                }
                for ev in evidences
            ],
        }

    @staticmethod
    def fuse_boxes(
        structured_box_norm: tuple[int, int, int, int],
        visual_box_norm: tuple[int, int, int, int],
        *,
        max_drift_norm: int = 120,
        min_iou: float = 0.2,
    ) -> PerceptionConflictResult:
        return PerceptionConflictGuard.check_boxes(
            structured_box_norm,
            visual_box_norm,
            max_drift_norm=max_drift_norm,
            min_iou=min_iou,
        )

    @staticmethod
    def fuse_world_attribute(
        world_model: WorldModel,
        scope: str,
        entity_id: str,
        attr: str,
        *,
        rel_tol: float = 0.05,
        conflict_ratio: float = 0.25,
    ) -> dict[str, Any]:
        """Fuse all independent source observations for ``(scope, entity_id, attr)``."""
        obs_by_source = world_model.get_source_observations(scope, entity_id)
        evidences: list[Evidence] = []
        for src_name, ent in obs_by_source.items():
            if attr in ent.attributes:
                evidences.append(
                    Evidence(
                        source=src_name,
                        kind=f"{scope}:{entity_id}.{attr}",
                        value=ent.attributes[attr],
                        confidence=ent.attr_confidences.get(attr, ent.confidence),
                        reliability=ent.confidence,
                    )
                )
        if not evidences:
            return {"ok": False, "value": None, "confidence": 0.0, "conflict": False, "sources": []}
        if all(isinstance(ev.value, (int, float)) and not isinstance(ev.value, bool) for ev in evidences):
            return EvidenceFusion.fuse_numeric(evidences, rel_tol=rel_tol)
        return EvidenceFusion.fuse_categorical(evidences, conflict_ratio=conflict_ratio)


def _dig_mapping(data: Any, dotted: str) -> tuple[bool, Any]:
    if not isinstance(data, dict):
        return False, None
    if dotted in data:
        return True, data[dotted]
    cur: Any = data
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _parse_literal(raw: str) -> Any:
    text = raw.strip()
    low = text.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("none", "null"):
        return None
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return text


def _compare(op: str, actual: Any, expected: Any) -> bool:
    if op == "==":
        return actual == expected
    if op == "!=":
        return actual != expected
    if op == ">":
        return actual is not None and expected is not None and actual > expected
    if op == ">=":
        return actual is not None and expected is not None and actual >= expected
    if op == "<":
        return actual is not None and expected is not None and actual < expected
    if op == "<=":
        return actual is not None and expected is not None and actual <= expected
    if op == "contains":
        return actual is not None and expected in actual
    if op == "in":
        return expected is not None and actual in expected
    if op == "exists":
        return actual is not None
    if op == "nonempty":
        return bool(actual)
    return False


class ExpectationEvaluator:
    """Evaluates declarative expectations, file assertions, and custom ``@verifier`` predicates."""

    def __init__(self) -> None:
        self._verifiers: dict[str, Callable[..., Any]] = {}

    def register_verifier(self, name: str, fn: Callable[..., Any]) -> None:
        clean = name.strip()
        if not clean:
            raise ValueError("verifier name must be non-empty")
        self._verifiers[clean] = fn

    def list_verifiers(self) -> list[str]:
        return sorted(self._verifiers.keys())

    def _resolve_value(
        self,
        target: str,
        *,
        world_model: WorldModel | None,
        action_result: dict[str, Any] | None,
    ) -> tuple[bool, Any, float, list[Evidence], dict[str, Any] | None]:
        # 1. Direct lookup in action_result
        if action_result is not None:
            found, val = _dig_mapping(action_result, target)
            if found:
                conf = float(action_result.get("confidence", 1.0))
                return (
                    True,
                    val,
                    conf,
                    [Evidence(source="action_result", kind=target, value=val, confidence=conf)],
                    None,
                )

        # 2. WorldModel lookup + multi-source conflict check
        if world_model is not None:
            found, val, ent = world_model.query(target)
            if found and ent is not None:
                attr_name = target.split(".")[-1]
                fused = EvidenceFusion.fuse_world_attribute(
                    world_model,
                    ent.scope,
                    ent.entity_id,
                    attr_name,
                )
                conflict_info: dict[str, Any] | None = None
                conf = float(ent.attr_confidences.get(attr_name, ent.confidence))
                ev_list = [
                    Evidence(
                        source=ent.source,
                        kind=f"{ent.scope}:{ent.entity_id}.{attr_name}",
                        value=val,
                        confidence=conf,
                    )
                ]
                if fused.get("conflict"):
                    conflict_info = {
                        "target": target,
                        "scope": ent.scope,
                        "entity_id": ent.entity_id,
                        "attr": attr_name,
                        "sources": fused.get("sources", []),
                    }
                    conf = float(fused.get("confidence", conf))
                return True, val, conf, ev_list, conflict_info

        return False, None, 0.0, [], None

    def _resolve_from_snapshot(self, target: str, snapshot: ObservationSnapshot | None) -> tuple[bool, Any]:
        if snapshot is None:
            return False, None
        parts = target.split(".")
        for ent in snapshot.entities.values():
            if target in ent.attributes:
                return True, ent.attributes[target]
            if target.startswith(f"{ent.scope}."):
                rest = target[len(ent.scope) + 1 :]
                if rest.startswith(f"{ent.entity_id}."):
                    rest = rest[len(ent.entity_id) + 1 :]
                ok, val = _dig_mapping(ent.attributes, rest)
                if ok:
                    return True, val
            ok, val = _dig_mapping(ent.attributes, ".".join(parts))
            if ok:
                return True, val
        return False, None

    def _eval_file_assertion(self, path_str: str, mode: str) -> ExpectationCheckResult:
        clean = path_str.strip().strip("'\"")
        expr = f"file:{clean} {mode}"
        if is_unc_or_device_path(clean):
            return ExpectationCheckResult(
                expression=expr,
                ok=False,
                actual=None,
                expected=mode,
                confidence=1.0,
                detail=f"UNC or device path blocked: {clean}",
            )
        p = Path(clean)
        exists = p.is_file()
        size = p.stat().st_size if exists else 0
        ok = exists if mode.lower() == "exists" else (exists and size > 0)
        return ExpectationCheckResult(
            expression=expr,
            ok=ok,
            actual={"exists": exists, "size_bytes": size},
            expected=mode,
            confidence=1.0,
            evidence=[
                Evidence(
                    source="filesystem",
                    kind=expr,
                    value={"exists": exists, "size_bytes": size},
                    confidence=1.0,
                )
            ],
            detail="" if ok else f"file check failed (exists={exists}, size={size})",
        )

    def _eval_custom_verifier(
        self,
        name: str,
        kwargs: dict[str, Any],
        *,
        world_model: WorldModel | None,
        action_result: dict[str, Any] | None,
        context: dict[str, Any] | None,
    ) -> ExpectationCheckResult:
        fn = self._verifiers.get(name)
        expr = f"{name}({kwargs})" if kwargs else name
        if fn is None:
            return ExpectationCheckResult(
                expression=expr,
                ok=False,
                detail=f"UNKNOWN_VERIFIER:{name}",
                confidence=0.0,
            )
        call_ctx = {
            "world_model": world_model,
            "action_result": action_result or {},
            **(context or {}),
        }
        try:
            raw = fn(call_ctx, **kwargs)
        except TypeError:
            try:
                raw = fn(**kwargs)
            except Exception as exc:  # noqa: BLE001
                return ExpectationCheckResult(
                    expression=expr,
                    ok=False,
                    detail=f"VERIFIER_ERROR:{type(exc).__name__}:{exc}",
                    confidence=0.0,
                )
        except Exception as exc:  # noqa: BLE001
            return ExpectationCheckResult(
                expression=expr,
                ok=False,
                detail=f"VERIFIER_ERROR:{type(exc).__name__}:{exc}",
                confidence=0.0,
            )

        if isinstance(raw, ExpectationCheckResult):
            return raw
        if isinstance(raw, bool):
            return ExpectationCheckResult(expression=expr, ok=raw, actual=raw, expected=True)
        if isinstance(raw, tuple) and len(raw) >= 2:
            return ExpectationCheckResult(
                expression=expr,
                ok=bool(raw[0]),
                detail=str(raw[1]),
                actual=raw[0],
                expected=True,
            )
        if isinstance(raw, dict):
            ok = bool(raw.get("ok", True))
            conf = float(raw.get("confidence", 1.0))
            conflict = bool(raw.get("conflict", False))
            detail = str(raw.get("detail", "") or raw.get("reason", ""))
            return ExpectationCheckResult(
                expression=expr,
                ok=ok and not conflict,
                actual=raw.get("actual", raw),
                expected=raw.get("expected", True),
                confidence=conf,
                conflict=conflict,
                evidence=[
                    Evidence(
                        source=f"verifier:{name}",
                        kind=name,
                        value=raw,
                        confidence=conf,
                    )
                ],
                detail=detail,
            )
        return ExpectationCheckResult(expression=expr, ok=bool(raw), actual=raw, expected=True)

    def _eval_single_target_expectation(
        self,
        target: str,
        spec: Any,
        *,
        world_model: WorldModel | None,
        action_result: dict[str, Any] | None,
        pre_snapshot: ObservationSnapshot | None,
        conflicts_out: list[dict[str, Any]],
    ) -> ExpectationCheckResult:
        found, actual, conf, ev_list, conflict_info = self._resolve_value(
            target,
            world_model=world_model,
            action_result=action_result,
        )
        if conflict_info is not None:
            conflicts_out.append(conflict_info)

        # Operator tuple: (op, expected)
        if isinstance(spec, tuple) and len(spec) == 2 and isinstance(spec[0], str):
            op, expected = spec[0].strip(), spec[1]
            if op in ("+=", "-=") and isinstance(expected, (int, float)):
                pre_found, pre_val = self._resolve_from_snapshot(target, pre_snapshot)
                delta = float(expected) if op == "+=" else -float(expected)
                exp_val = (
                    (float(pre_val) + delta) if (pre_found and isinstance(pre_val, (int, float))) else delta
                )
                ok = found and isinstance(actual, (int, float)) and abs(float(actual) - exp_val) <= 1e-6
                return ExpectationCheckResult(
                    expression=f"{target} {op} {expected}",
                    ok=ok and conflict_info is None,
                    actual=actual,
                    expected=exp_val,
                    confidence=conf,
                    conflict=conflict_info is not None,
                    evidence=ev_list,
                    detail="" if ok else f"expected {exp_val}, got {actual}",
                )
            ok = found and _compare(op, actual, expected)
            return ExpectationCheckResult(
                expression=f"{target} {op} {expected!r}",
                ok=ok and conflict_info is None,
                actual=actual,
                expected=expected,
                confidence=conf,
                conflict=conflict_info is not None,
                evidence=ev_list,
                detail="" if ok else f"expected {op} {expected!r}, got {actual!r}",
            )

        # Relative delta string like "+1" or "-2"
        if isinstance(spec, str):
            dm = _DELTA_RE.match(spec)
            if dm is not None:
                sign = 1.0 if dm.group(1) == "+" else -1.0
                delta = sign * float(dm.group(2))
                pre_found, pre_val = self._resolve_from_snapshot(target, pre_snapshot)
                base = float(pre_val) if (pre_found and isinstance(pre_val, (int, float))) else 0.0
                exp_val = base + delta
                ok = found and isinstance(actual, (int, float)) and abs(float(actual) - exp_val) <= 1e-6
                return ExpectationCheckResult(
                    expression=f"{target} {spec}",
                    ok=ok and conflict_info is None,
                    actual=actual,
                    expected=exp_val,
                    confidence=conf,
                    conflict=conflict_info is not None,
                    evidence=ev_list,
                    detail="" if ok else f"expected {exp_val} (base={base}, delta={delta}), got {actual}",
                )

        ok = found and actual == spec
        return ExpectationCheckResult(
            expression=f"{target} == {spec!r}",
            ok=ok and conflict_info is None,
            actual=actual,
            expected=spec,
            confidence=conf,
            conflict=conflict_info is not None,
            evidence=ev_list,
            detail="" if ok else f"expected {spec!r}, got {actual!r}",
        )

    def _eval_string_assertion(
        self,
        raw: str,
        *,
        world_model: WorldModel | None,
        action_result: dict[str, Any] | None,
        pre_snapshot: ObservationSnapshot | None,
        context: dict[str, Any] | None,
        conflicts_out: list[dict[str, Any]],
    ) -> ExpectationCheckResult:
        text = raw.strip()
        fm = _FILE_ASSERT_RE.match(text)
        if fm is not None:
            return self._eval_file_assertion(fm.group(1), fm.group(2))

        cm = _CALL_ASSERT_RE.match(text)
        if cm is not None:
            vname = cm.group(1)
            raw_args = cm.group(2).strip()
            kwargs: dict[str, Any] = {}
            if raw_args:
                call_ast = ast.parse(f"f({raw_args})", mode="eval").body
                if isinstance(call_ast, ast.Call):
                    for kw in call_ast.keywords:
                        if kw.arg:
                            kwargs[kw.arg] = ast.literal_eval(kw.value)
            return self._eval_custom_verifier(
                vname,
                kwargs,
                world_model=world_model,
                action_result=action_result,
                context=context,
            )

        if text in self._verifiers:
            return self._eval_custom_verifier(
                text,
                {},
                world_model=world_model,
                action_result=action_result,
                context=context,
            )

        em = _EXPR_RE.match(text)
        if em is not None:
            target, op, rhs = em.group(1), em.group(2), _parse_literal(em.group(3))
            return self._eval_single_target_expectation(
                target,
                (op, rhs),
                world_model=world_model,
                action_result=action_result,
                pre_snapshot=pre_snapshot,
                conflicts_out=conflicts_out,
            )

        return ExpectationCheckResult(
            expression=text,
            ok=False,
            detail=f"UNPARSEABLE_ASSERTION:{text}",
            confidence=0.0,
        )

    def evaluate(
        self,
        expectations: dict[str, Any] | Sequence[str | Expectation | dict[str, Any]],
        *,
        world_model: WorldModel | None = None,
        action_result: dict[str, Any] | None = None,
        pre_snapshot: ObservationSnapshot | None = None,
        context: dict[str, Any] | None = None,
    ) -> VerificationReport:
        """Evaluate expectations/assertions and return a typed :class:`VerificationReport`."""
        checks: list[ExpectationCheckResult] = []
        conflicts: list[dict[str, Any]] = []

        if isinstance(expectations, dict):
            for key, spec in expectations.items():
                checks.append(
                    self._eval_single_target_expectation(
                        str(key),
                        spec,
                        world_model=world_model,
                        action_result=action_result,
                        pre_snapshot=pre_snapshot,
                        conflicts_out=conflicts,
                    )
                )
        else:
            for item in expectations:
                if isinstance(item, Expectation):
                    checks.append(
                        self._eval_single_target_expectation(
                            item.target,
                            (item.op, item.expected),
                            world_model=world_model,
                            action_result=action_result,
                            pre_snapshot=pre_snapshot,
                            conflicts_out=conflicts,
                        )
                    )
                elif isinstance(item, str):
                    checks.append(
                        self._eval_string_assertion(
                            item,
                            world_model=world_model,
                            action_result=action_result,
                            pre_snapshot=pre_snapshot,
                            context=context,
                            conflicts_out=conflicts,
                        )
                    )
                elif isinstance(item, dict):
                    if "verifier" in item:
                        vname = str(item["verifier"])
                        vargs = dict(item.get("args", {}) or {})
                        checks.append(
                            self._eval_custom_verifier(
                                vname,
                                vargs,
                                world_model=world_model,
                                action_result=action_result,
                                context=context,
                            )
                        )
                    else:
                        for k, v in item.items():
                            checks.append(
                                self._eval_single_target_expectation(
                                    str(k),
                                    v,
                                    world_model=world_model,
                                    action_result=action_result,
                                    pre_snapshot=pre_snapshot,
                                    conflicts_out=conflicts,
                                )
                            )

        passed = sum(1 for c in checks if c.ok)
        total = len(checks)
        any_conflict = bool(conflicts) or any(c.conflict for c in checks)
        all_ok = (passed == total) and not any_conflict
        avg_conf = (sum(c.confidence for c in checks) / total) if total else 1.0
        summary = (
            f"VERIFIED ({passed}/{total} passed)"
            if all_ok
            else f"CONFLICT ({len(conflicts)} conflicts, {passed}/{total} passed)"
            if any_conflict
            else f"FAILED ({passed}/{total} passed)"
        )
        return VerificationReport(
            ok=all_ok,
            summary=summary,
            checks=checks,
            conflicts=conflicts,
            confidence=round(avg_conf, 4),
        )


__all__ = [
    "EvidenceFusion",
    "ExpectationEvaluator",
]
