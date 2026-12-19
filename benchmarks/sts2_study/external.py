"""Recount published AlphaDefect tables. The default path uses local CSVs only."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
from urllib.request import urlopen

from .paired import compare

REV = "e7b9e721301563f6058285f637e0052b7708c17e"
URL = f"https://raw.githubusercontent.com/hmty-CHEN/AlphaDefect-Public/{REV}/results"
TABLE = "table3/table3_ironclad_r1_"
PAIRS = {
    "R1_search_vs_greedy": (TABLE + "greedy", TABLE + "search-boss-elite"),
    "R1_sims0_vs_greedy": (TABLE + "greedy", TABLE + "greedy-sims0"),
    "AB1_no_entity_ID": ("ablation/A0_074B_raw", "ablation/E1_074B_raw"),
    "AB1_no_engine_preview": ("ablation/A0_074B_raw", "ablation/E3_074B_raw"),
    "AB1_no_combat_practice": ("ablation/A0_074B_raw", "ablation/A1_074B_raw"),
}


def recount(folder: Path, fetch: bool = False) -> dict:
    paths = sorted({p for pair in PAIRS.values() for p in pair})
    hashes = {}
    outcomes: dict[str, dict[str, int]] = {}
    for name in paths:
        path = folder / (name.split("/")[-1] + ".csv")
        if fetch and not path.exists():
            with urlopen(f"{URL}/{name}.csv", timeout=45) as response:
                raw = response.read(1_000_001)
            if len(raw) > 1_000_000:
                raise ValueError("unexpected file size")
        else:
            raw = path.read_bytes()
        rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=None)))
        trials = {r["seed"]: int(r["win"]) for r in rows}
        if len(trials) != 1000 or len(rows) != 1000 or "" in trials:
            raise ValueError(f"unexpected seed set: {name}")
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as f:
                f.write(raw)
        hashes[name + ".csv"] = hashlib.sha256(raw).hexdigest()
        outcomes[name] = trials
    return {
        "source": URL,
        "scope": "External Ironclad A10, v0.113.1, not Patchwork. R1 and AB1 are separate pools.",
        "sha256": hashes,
        "results": {key: compare(outcomes[a], outcomes[b]) for key, (a, b) in PAIRS.items()},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path)
    parser.add_argument("--fetch", action="store_true", help="Fetch only missing upstream CSVs into cache")
    args = parser.parse_args()
    result = recount(args.cache, args.fetch)
    reference = Path(__file__).with_name("external_results.json")
    if reference.exists() and result != json.loads(reference.read_text(encoding="utf-8")):
        raise ValueError("mismatch with recorded input hashes or results")
    print(json.dumps(result, indent=2))
