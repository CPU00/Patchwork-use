"""Local inventory only. No keys, provider imports, probes or network."""

import argparse
import json
import os
import platform
import shutil
import sys
from importlib.util import find_spec
from pathlib import Path
from typing import Any


def report() -> dict[str, object]:
    override = os.environ.get("FFMPEG_PATH")
    return {
        "scope": "local_inventory_only",
        "python": platform.python_version(),
        "pillow_available": find_spec("PIL") is not None,
        "game_pack_available": find_spec("patchwork_pack_game") is not None,
        "ffmpeg_found": bool((override and Path(override).is_file()) or shutil.which("ffmpeg")),
        "cloud": "unchecked",
    }


def diagnose(args: argparse.Namespace) -> int:
    data = report()
    print(json.dumps(data) if args.as_json else "\n".join(f"{k}: {v}" for k, v in data.items()))
    return 0


def add_doctor(sub: Any) -> None:
    doctor = sub.add_parser("doctor", help="List local dependencies without connecting to providers")
    doctor.add_argument("--json", action="store_true", dest="as_json")
    doctor.set_defaults(func=diagnose)


def main() -> int:
    if sys.argv[1:2] == ["doctor"]:
        parser = argparse.ArgumentParser(prog="patchwork-use")
        add_doctor(parser.add_subparsers(required=True))
        return diagnose(parser.parse_args())
    from .cli import main as run_cli

    return run_cli()


if __name__ == "__main__":
    print(json.dumps(report()))
