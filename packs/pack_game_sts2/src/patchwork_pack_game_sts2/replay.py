"""Replay timestamped local images without a game, model, or network."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from .vision import Sample, ScreenEvidence, TemplateProbe


def replay(manifest: Path) -> dict[str, Any]:
    """Keep abstentions in the denominator. Labels are held out from the detector."""
    from PIL import Image

    config = json.loads(manifest.read_text(encoding="utf-8-sig"))

    def load(name: str) -> Image.Image:
        file = (manifest.parent / name).resolve()
        if not file.is_relative_to(manifest.parent.resolve()):
            raise ValueError("image outside recording directory")
        with Image.open(file) as img:
            return img.convert("RGB")

    detector = TemplateProbe(
        tuple(config["size"]),
        tuple(config["roi"]),
        load(config["ready"]),
        load(config["blocked"]),
        max_error=config.get("max_error", 6),
        min_gap=config.get("min_gap", 12),
    )
    stream = ScreenEvidence("replay", ttl_ms=config.get("ttl_ms", 400))
    counts: Counter[str] = Counter()
    events = []
    for index, row in enumerate(config["frames"]):
        ms = row["ms"]
        if type(ms) is not int or ms < 0:
            raise ValueError("expected integer capture time in ms")
        frame = Sample(index, ms * 1_000_000, load(row["file"]), "replay")
        if not stream.push(frame, detector(frame.image)):
            raise ValueError("capture times must increase")
        obs = stream.read(frame.timestamp_ns)
        truth = row["label"]
        if truth not in ("ready_marker", "blocker", "unknown"):
            raise ValueError("invalid label")
        counts[f"{truth}->{obs['kind']}"] += 1
        events.append({"ms": ms, "label": truth, **obs})
    if not events:
        raise ValueError("no frames")
    return {"total": len(events), "confusion": dict(counts), "events": events}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    print(json.dumps(replay(parser.parse_args().manifest), indent=2))
