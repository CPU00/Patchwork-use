import json

import pytest
from PIL import Image

from patchwork_pack_game_sts2.replay import replay


def test_replay_counts_abstention_and_false_clear(tmp_path):
    for name in ("black", "white", "gray"):
        Image.new("RGB", (5, 5), name).save(tmp_path / (name + ".png"))
    config = {
        "size": [5, 5],
        "roi": [0, 0, 5, 5],
        "ready": "black.png",
        "blocked": "white.png",
        "frames": [
            {"ms": 0, "file": "black.png", "label": "ready_marker"},
            {"ms": 20, "file": "black.png", "label": "blocker"},
            {"ms": 30, "file": "white.png", "label": "blocker"},
            {"ms": 50, "file": "gray.png", "label": "unknown"},
        ],
    }
    path = tmp_path / "clip.json"
    path.write_text(json.dumps(config))
    assert replay(path)["confusion"] == {
        "ready_marker->unknown": 1,
        "blocker->ready_marker": 1,
        "blocker->blocker": 1,
        "unknown->unknown": 1,
    }
    config["frames"][1]["ms"] = 0
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="increase"):
        replay(path)
