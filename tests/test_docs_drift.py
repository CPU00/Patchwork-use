"""Automated tests for documentation drift, link integrity, and count parity."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Callable, cast

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "check_docs_drift.py"


def _load_run_checks() -> Callable[[Path], dict[str, Any]]:
    spec = importlib.util.spec_from_file_location("check_docs_drift", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None, f"Cannot load {SCRIPT_PATH}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fn = getattr(module, "run_checks")
    return cast(Callable[[Path], dict[str, Any]], fn)


def test_docs_drift_gate_passes() -> None:
    run_checks = _load_run_checks()
    report = run_checks(PROJECT_ROOT)
    assert report["broken_links"] == [], f"Broken markdown links: {report['broken_links']}"
    assert report["stale_drift_hits"] == [], f"Stale drift hits: {report['stale_drift_hits']}"
    assert report["parity_errors"] == [], f"Code/doc parity errors: {report['parity_errors']}"
    assert report["leak_hits"] == [], f"Leak hits: {report['leak_hits']}"
    assert report["ok"] is True, f"Doc drift gate failed: {report['errors']}"
