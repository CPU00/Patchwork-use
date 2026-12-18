"""Independent OutcomeVerifier for machine-checkable skill pre/postconditions."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import csv
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from PIL import Image

from ..core.coords import localized_roi_mad
from ..kernel.paths import is_unc_or_device_path
from .schema import ConditionSpec, render_params


@dataclass(slots=True)
class VerificationCheckResult:
    """Result of evaluating a single :class:`ConditionSpec`."""

    kind: str
    ok: bool
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class OutcomeVerificationReport:
    """Aggregated outcome verification report across all checked conditions."""

    ok: bool
    checks: list[VerificationCheckResult]
    summary: str = ""


class OutcomeVerifier:
    """Independent outcome verifier that evaluates concrete file, data, UI, and ROI assertions.

    Never trusts a mere frame change alone unless explicitly paired with quantitative ROI MAD
    and/or concrete artifact/state checks.
    """

    def verify_one(
        self,
        condition: ConditionSpec,
        *,
        params: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> VerificationCheckResult:
        """Evaluate one :class:`ConditionSpec` with parameter substitution and runtime context."""
        rendered = render_params(condition.params, params or {})
        cfg: dict[str, Any] = rendered if isinstance(rendered, dict) else {}
        ctx: dict[str, Any] = context or {}
        kind = condition.kind

        if kind == "file_exists":
            return self._check_file_exists(cfg, ctx)
        if kind == "file_nonempty":
            return self._check_file_nonempty(cfg, ctx)
        if kind == "json_valid":
            return self._check_json_valid(cfg, ctx)
        if kind == "csv_columns":
            return self._check_csv_columns(cfg, ctx)
        if kind == "window_title_contains":
            return self._check_window_title_contains(cfg, ctx)
        if kind == "dom_selector_visible":
            return self._check_dom_selector_visible(cfg, ctx)
        if kind == "db_table_changed":
            return self._check_db_table_changed(cfg, ctx)
        if kind == "roi_mad_above":
            return self._check_roi_mad_above(cfg, ctx)
        if kind == "process_exit_zero":
            return self._check_process_exit_zero(cfg, ctx)

        return VerificationCheckResult(
            kind=str(kind),
            ok=False,
            detail=f"Unsupported condition kind: {kind!r}",
        )

    def verify_all(
        self,
        conditions: Sequence[ConditionSpec],
        *,
        params: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> OutcomeVerificationReport:
        """Evaluate all conditions in sequence and return an :class:`OutcomeVerificationReport`."""
        checks = [self.verify_one(cond, params=params, context=context) for cond in conditions]
        passed = sum(1 for c in checks if c.ok)
        total = len(checks)
        ok = all(c.ok for c in checks)
        if total == 0:
            summary = "No conditions to verify (0/0 passed)."
        elif ok:
            summary = f"All {total}/{total} outcome checks passed."
        else:
            failed_kinds = ", ".join(c.kind for c in checks if not c.ok)
            summary = f"{passed}/{total} outcome checks passed; failed: {failed_kinds}."
        return OutcomeVerificationReport(ok=ok, checks=checks, summary=summary)

    @staticmethod
    def _extract_started_at_ns(ctx: dict[str, Any] | None) -> int | None:
        if not ctx:
            return None
        raw_ns = ctx.get("started_at_ns")
        if raw_ns is not None and isinstance(raw_ns, (int, float)) and not isinstance(raw_ns, bool):
            return int(raw_ns)
        raw_s = ctx.get("started_at")
        if raw_s is not None and isinstance(raw_s, (int, float)) and not isinstance(raw_s, bool):
            return int(float(raw_s) * 1_000_000_000)
        return None

    def _check_file_freshness(
        self,
        kind: str,
        p: Path,
        ctx: dict[str, Any] | None,
    ) -> VerificationCheckResult | None:
        started_at_ns = self._extract_started_at_ns(ctx)
        if started_at_ns is None:
            return None
        try:
            st = p.stat()
        except OSError as exc:
            return VerificationCheckResult(
                kind=kind,
                ok=False,
                detail=f"Failed to stat file {p}: {exc}",
                evidence={"path": str(p), "error": str(exc)},
            )
        pre_states = ctx.get("_preexisting_file_states") if ctx else None
        if isinstance(pre_states, dict) and not is_unc_or_device_path(p):
            p_key = str(p.resolve(strict=False))
            if p_key in pre_states:
                prev = pre_states[p_key]
                if prev is None:
                    # File did not exist at step start, so it was created during execution.
                    return None
                if isinstance(prev, tuple) and len(prev) == 2:
                    prev_mtime_ns, prev_size = prev
                    if (int(st.st_mtime_ns), int(st.st_size)) == (int(prev_mtime_ns), int(prev_size)):
                        return VerificationCheckResult(
                            kind=kind,
                            ok=False,
                            detail=(
                                f"STALE_PREEXISTING_FILE: {p} predates step start "
                                f"(mtime_ns={st.st_mtime_ns}, started_at_ns={started_at_ns})."
                            ),
                            evidence={
                                "path": str(p),
                                "exists": True,
                                "mtime_ns": int(st.st_mtime_ns),
                                "started_at_ns": started_at_ns,
                                "error": "STALE_PREEXISTING_FILE",
                            },
                        )
                    if int(st.st_mtime_ns) > int(prev_mtime_ns) or int(st.st_size) != int(prev_size):
                        return None
        if int(st.st_mtime_ns) < started_at_ns:
            return VerificationCheckResult(
                kind=kind,
                ok=False,
                detail=(
                    f"STALE_PREEXISTING_FILE: {p} predates step start "
                    f"(mtime_ns={st.st_mtime_ns} < started_at_ns={started_at_ns})."
                ),
                evidence={
                    "path": str(p),
                    "exists": True,
                    "mtime_ns": int(st.st_mtime_ns),
                    "started_at_ns": started_at_ns,
                    "error": "STALE_PREEXISTING_FILE",
                },
            )
        return None

    def _check_file_exists(
        self,
        cfg: dict[str, Any],
        ctx: dict[str, Any] | None = None,
    ) -> VerificationCheckResult:
        raw_path = str(cfg.get("path", "")).strip()
        if not raw_path:
            return VerificationCheckResult(kind="file_exists", ok=False, detail="Missing 'path' parameter.")
        p = Path(raw_path)
        exists = p.is_file()
        if not exists:
            return VerificationCheckResult(
                kind="file_exists",
                ok=False,
                detail=f"File not found: {p}",
                evidence={"path": str(p), "exists": False},
            )
        stale = self._check_file_freshness("file_exists", p, ctx)
        if stale is not None:
            return stale
        return VerificationCheckResult(
            kind="file_exists",
            ok=True,
            detail=f"File exists: {p}",
            evidence={"path": str(p), "exists": True},
        )

    def _check_file_nonempty(
        self,
        cfg: dict[str, Any],
        ctx: dict[str, Any] | None = None,
    ) -> VerificationCheckResult:
        raw_path = str(cfg.get("path", "")).strip()
        min_bytes = max(1, int(cfg.get("min_bytes", 1)))
        if not raw_path:
            return VerificationCheckResult(kind="file_nonempty", ok=False, detail="Missing 'path' parameter.")
        p = Path(raw_path)
        if not p.is_file():
            return VerificationCheckResult(
                kind="file_nonempty",
                ok=False,
                detail=f"File not found: {p}",
                evidence={"path": str(p), "exists": False, "size_bytes": 0, "min_bytes": min_bytes},
            )
        stale = self._check_file_freshness("file_nonempty", p, ctx)
        if stale is not None:
            return stale
        size = int(p.stat().st_size)
        ok = size >= min_bytes
        return VerificationCheckResult(
            kind="file_nonempty",
            ok=ok,
            detail=f"File size {size} bytes (min {min_bytes}).",
            evidence={"path": str(p), "exists": True, "size_bytes": size, "min_bytes": min_bytes},
        )

    def _check_json_valid(
        self,
        cfg: dict[str, Any],
        ctx: dict[str, Any] | None = None,
    ) -> VerificationCheckResult:
        raw_path = str(cfg.get("path", "")).strip()
        required_keys = [str(k) for k in (cfg.get("required_keys") or [])]
        if not raw_path:
            return VerificationCheckResult(kind="json_valid", ok=False, detail="Missing 'path' parameter.")
        p = Path(raw_path)
        if not p.is_file():
            return VerificationCheckResult(
                kind="json_valid",
                ok=False,
                detail=f"JSON file not found: {p}",
                evidence={"path": str(p), "exists": False},
            )
        stale = self._check_file_freshness("json_valid", p, ctx)
        if stale is not None:
            return stale
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return VerificationCheckResult(
                kind="json_valid",
                ok=False,
                detail=f"Invalid JSON in {p}: {exc}",
                evidence={"path": str(p), "error": str(exc)},
            )
        if required_keys:
            if not isinstance(parsed, dict):
                return VerificationCheckResult(
                    kind="json_valid",
                    ok=False,
                    detail="JSON root is not an object; cannot verify required_keys.",
                    evidence={"path": str(p), "required_keys": required_keys, "root_type": type(parsed).__name__},
                )
            missing = [k for k in required_keys if k not in parsed]
            if missing:
                return VerificationCheckResult(
                    kind="json_valid",
                    ok=False,
                    detail=f"JSON missing required keys: {missing}",
                    evidence={"path": str(p), "missing_keys": missing, "required_keys": required_keys},
                )
        return VerificationCheckResult(
            kind="json_valid",
            ok=True,
            detail=f"Valid JSON at {p}.",
            evidence={"path": str(p), "required_keys": required_keys},
        )

    def _check_csv_columns(
        self,
        cfg: dict[str, Any],
        ctx: dict[str, Any] | None = None,
    ) -> VerificationCheckResult:
        raw_path = str(cfg.get("path", "")).strip()
        expected = [str(c) for c in (cfg.get("expected_columns") or cfg.get("columns") or [])]
        min_rows = max(0, int(cfg.get("min_rows", 0)))
        delimiter = str(cfg.get("delimiter", ",")) or ","
        if not raw_path:
            return VerificationCheckResult(kind="csv_columns", ok=False, detail="Missing 'path' parameter.")
        p = Path(raw_path)
        if not p.is_file():
            return VerificationCheckResult(
                kind="csv_columns",
                ok=False,
                detail=f"CSV file not found: {p}",
                evidence={"path": str(p), "exists": False},
            )
        stale = self._check_file_freshness("csv_columns", p, ctx)
        if stale is not None:
            return stale
        try:
            with p.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.reader(fh, delimiter=delimiter)
                header = next(reader, None)
                if header is None:
                    return VerificationCheckResult(
                        kind="csv_columns",
                        ok=False,
                        detail=f"CSV file is empty: {p}",
                        evidence={"path": str(p), "header": [], "row_count": 0},
                    )
                normalized_header = [col.strip() for col in header]
                row_count = sum(1 for row in reader if any(cell.strip() for cell in row))
        except OSError as exc:
            return VerificationCheckResult(
                kind="csv_columns",
                ok=False,
                detail=f"Failed reading CSV {p}: {exc}",
                evidence={"path": str(p), "error": str(exc)},
            )

        missing = [col for col in expected if col not in normalized_header]
        rows_ok = row_count >= min_rows
        ok = (not missing) and rows_ok
        if missing:
            detail = f"CSV missing expected columns: {missing}"
        elif not rows_ok:
            detail = f"CSV has {row_count} data rows; expected at least {min_rows}."
        else:
            detail = f"CSV verified ({len(normalized_header)} columns, {row_count} data rows)."
        return VerificationCheckResult(
            kind="csv_columns",
            ok=ok,
            detail=detail,
            evidence={
                "path": str(p),
                "header": normalized_header,
                "missing_columns": missing,
                "row_count": row_count,
                "min_rows": min_rows,
            },
        )

    def _check_window_title_contains(
        self,
        cfg: dict[str, Any],
        ctx: dict[str, Any],
    ) -> VerificationCheckResult:
        expected = str(cfg.get("substring", cfg.get("contains", cfg.get("expected", ""))))
        case_sensitive = bool(cfg.get("case_sensitive", False))
        actual = str(ctx.get("window_title", ""))
        if not expected:
            return VerificationCheckResult(
                kind="window_title_contains",
                ok=False,
                detail="Missing 'substring' parameter.",
            )
        if case_sensitive:
            ok = expected in actual
        else:
            ok = expected.lower() in actual.lower()
        return VerificationCheckResult(
            kind="window_title_contains",
            ok=ok,
            detail=(
                f"Window title {actual!r} contains {expected!r}."
                if ok
                else f"Window title {actual!r} does not contain {expected!r}."
            ),
            evidence={"window_title": actual, "expected": expected, "case_sensitive": case_sensitive},
        )

    def _check_dom_selector_visible(
        self,
        cfg: dict[str, Any],
        ctx: dict[str, Any],
    ) -> VerificationCheckResult:
        selector = str(cfg.get("selector", "")).strip()
        if not selector:
            return VerificationCheckResult(
                kind="dom_selector_visible",
                ok=False,
                detail="Missing 'selector' parameter.",
            )
        visible_src = ctx.get("visible_selectors")
        ok = False
        if callable(visible_src):
            checker: Callable[[str], Any] = visible_src
            ok = bool(checker(selector))
        elif isinstance(visible_src, dict):
            ok = bool(visible_src.get(selector, False))
        elif isinstance(visible_src, (set, frozenset, list, tuple)):
            ok = selector in visible_src
        return VerificationCheckResult(
            kind="dom_selector_visible",
            ok=ok,
            detail=(
                f"DOM selector {selector!r} is visible."
                if ok
                else f"DOM selector {selector!r} is not visible."
            ),
            evidence={"selector": selector, "visible": ok},
        )

    def _check_db_table_changed(
        self,
        cfg: dict[str, Any],
        ctx: dict[str, Any],
    ) -> VerificationCheckResult:
        raw_table = cfg.get("table")
        raw_tables = cfg.get("tables")
        expected_tables: list[str] = []
        if isinstance(raw_table, str) and raw_table.strip():
            expected_tables.append(raw_table.strip())
        elif isinstance(raw_tables, (list, tuple, set)):
            expected_tables.extend(str(t).strip() for t in raw_tables if str(t).strip())
        if not expected_tables:
            return VerificationCheckResult(
                kind="db_table_changed",
                ok=False,
                detail="Missing 'table' or 'tables' parameter.",
            )

        changed_src = ctx.get("db_changed_tables")
        changed_set: set[str] = set()
        if isinstance(changed_src, dict):
            changed_set = {str(k) for k, v in changed_src.items() if bool(v)}
        elif isinstance(changed_src, (set, frozenset, list, tuple)):
            changed_set = {str(x) for x in changed_src}

        missing = [t for t in expected_tables if t not in changed_set]
        ok = len(missing) == 0
        return VerificationCheckResult(
            kind="db_table_changed",
            ok=ok,
            detail=(
                f"DB tables changed: {expected_tables}."
                if ok
                else f"Expected DB tables did not change: {missing}."
            ),
            evidence={
                "expected_tables": expected_tables,
                "changed_tables": sorted(changed_set),
                "missing_tables": missing,
            },
        )

    def _check_roi_mad_above(
        self,
        cfg: dict[str, Any],
        ctx: dict[str, Any],
    ) -> VerificationCheckResult:
        before = cfg.get("frame_before", ctx.get("frame_before", ctx.get("before")))
        after = cfg.get("frame_after", ctx.get("frame_after", ctx.get("after")))
        if not isinstance(before, Image.Image) or not isinstance(after, Image.Image):
            return VerificationCheckResult(
                kind="roi_mad_above",
                ok=False,
                detail="Missing PIL Image 'frame_before' or 'frame_after' in context/params.",
            )
        x_norm = int(cfg.get("x_norm", 500))
        y_norm = int(cfg.get("y_norm", 500))
        radius_px = int(cfg.get("radius_px", 48))
        threshold = float(cfg.get("threshold", cfg.get("min_mad", 1.0)))
        mad = localized_roi_mad(before, after, x_norm, y_norm, radius_px=radius_px)
        ok = mad > threshold
        return VerificationCheckResult(
            kind="roi_mad_above",
            ok=ok,
            detail=f"ROI MAD={mad:.3f} (threshold > {threshold:.3f}).",
            evidence={
                "mad": mad,
                "threshold": threshold,
                "x_norm": x_norm,
                "y_norm": y_norm,
                "radius_px": radius_px,
            },
        )

    def _check_process_exit_zero(
        self,
        cfg: dict[str, Any],
        ctx: dict[str, Any],
    ) -> VerificationCheckResult:
        _ = cfg  # Never fall back to condition config for observed exit_code.
        exit_code = ctx.get("exit_code")
        if exit_code is None or not isinstance(exit_code, int) or isinstance(exit_code, bool):
            return VerificationCheckResult(
                kind="process_exit_zero",
                ok=False,
                detail="Observed exit_code missing from execution context.",
                evidence={"exit_code": exit_code},
            )
        ok = exit_code == 0
        return VerificationCheckResult(
            kind="process_exit_zero",
            ok=ok,
            detail=f"Process exit_code={exit_code!r} (expected 0).",
            evidence={"exit_code": exit_code},
        )


__all__ = [
    "OutcomeVerificationReport",
    "OutcomeVerifier",
    "VerificationCheckResult",
]
