"""Read a local fixture or opt in to a live local bridge. No writes."""

import argparse
import json
import time
from collections import deque
from pathlib import Path

from patchwork_use.runtime.session import Session

from patchwork_pack_game_sts2 import (
    LocalBridge,
    Probe,
    Sample,
    ScreenEvidence,
    TemplateProbe,
    create_sts2_pack,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["native", "visual", "hybrid"])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--port", type=int, help="CharTyr HTTP port on 127.0.0.1")
    group.add_argument("--snapshot", type=Path, help="offline decision-snapshot envelope")
    parser.add_argument("--require-marker", action="store_true")
    args = parser.parse_args()
    if args.mode == "visual" and (args.port is not None or args.snapshot):
        parser.error("visual cannot use a game bridge or decision file")
    if args.port is not None and args.mode != "native":
        parser.error("do not pair synthetic screen evidence with a real game")
    if args.require_marker and args.mode != "hybrid":
        parser.error("--require-marker is for hybrid")
    snapshot = visual = None
    if args.mode != "visual":
        if args.port is not None:
            bridge = LocalBridge(args.port)
            print(json.dumps(bridge.health()))
            snapshot = bridge.snapshot
        else:
            path = args.snapshot or Path(__file__).with_name("decision.json")
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            snapshot = lambda: data
    if args.mode != "native":
        # Synthetic crop pair intentionally represents a blocking overlay.
        from PIL import Image

        visual = ScreenEvidence("demo")
        patch = Image.new("RGB", (8, 8), "black")
        detector = TemplateProbe((32, 18), (2, 2, 10, 10), patch, Image.new("RGB", patch.size, "white"))
        image = Image.new("RGB", (32, 18), "black")
        image.paste("white", (2, 2, 10, 10))
        frame = Sample(source="demo", frame_id=1, timestamp_ns=time.time_ns(), image=image)
        visual.push(frame, detector(frame.image))

    probe = Probe(
        args.mode,
        snapshot=snapshot,
        visual=visual,
        policy="require_marker" if args.require_marker else "shadow",
    )
    audits = deque(maxlen=1)
    with Session(packs=[create_sts2_pack(probe, audits=audits)]) as session:
        response = session.act("sts2.inspect")
        if not response.ok:
            raise SystemExit(response.summary)
        observation = response.data["result"]["observation"]
        print(json.dumps({"agent": observation, "host_only": list(audits)}, ensure_ascii=False, indent=2))
        if observation["reason"] == "bridge_unavailable_or_invalid":
            raise SystemExit(1)


if __name__ == "__main__":
    main()
