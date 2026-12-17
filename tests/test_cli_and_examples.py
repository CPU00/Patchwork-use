"""Unit tests for ``patchwork_use.cli`` subcommands and runnable ``examples/*.py`` scripts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from patchwork_use.cli import main as cli_main

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_cli_subcommands_dry_run_selftest_stage_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for argv in (
        ["dry-run", "--incident-root", str(tmp_path / "inc")],
        ["selftest"],
        ["stage-check"],
    ):
        rc = cli_main(argv)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True


@pytest.mark.parametrize(
    "script_rel",
    [
        "examples/minimal_dry_run.py",
        "examples/custom_adapter_demo.py",
        "examples/actuation_fabric_demo.py",
    ],
)
def test_examples_run_cleanly_offline(script_rel: str) -> None:
    script_path = PROJECT_ROOT / script_rel
    assert script_path.is_file(), f"Missing example script: {script_path}"

    env = dict(os.environ)
    src_dir = str(PROJECT_ROOT / "src")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_dir

    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(script_path)],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Example failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
