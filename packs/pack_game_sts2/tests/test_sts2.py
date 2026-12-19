import json
from collections import deque
from pathlib import Path

import pytest
from patchwork_use.runtime.session import Session
from patchwork_use.spi.pack import run_pack_conformance
from PIL import Image

from patchwork_pack_game_sts2 import (
    LocalBridge,
    Probe,
    Sample,
    ScreenEvidence,
    Signal,
    TemplateProbe,
    create_sts2_pack,
    normalize,
)
from patchwork_pack_game_sts2.pack import Policy

MS = 1_000_000


@pytest.fixture
def raw():
    return json.loads((Path(__file__).parents[1] / "examples/decision.json").read_text())


def frame(seq, ms, source="one"):
    return Sample(source=source, frame_id=seq, timestamp_ns=ms * MS, image=None)


def test_identity_and_target_not_descriptor(raw):
    combat = raw["data"]["state"]["combat"]
    combat["hand"][0]["targets"] = [0, 1, 1, 17, False]
    out = normalize(raw)
    assert out["candidates"] == [
        {"action": "play_card", "card_index": 0, "card_cid": 35, "target_index": 1},
        {"action": "play_card", "card_index": 2, "card_cid": 38},
    ]
    assert out["enemies"][1]["intents"][0]["hits"] == 2
    combat["hand"][0]["targets"] = []
    assert len(normalize(raw)["candidates"]) == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("actions_settled", False),
        ("can_use_combat_actions", False),
        ("modal_open", True),
        ("hand_in_card_selection", True),
        ("ending_turn_phase_one", True),
        ("is_paused", True),
        ("hand_in_card_play", True),
    ],
)
def test_transition(raw, key, value):
    raw["data"]["state"]["combat"]["action_readiness"][key] = value
    assert normalize(raw)["reason"] == "not_ready"
    assert not normalize(raw)["candidates"]


@pytest.mark.parametrize("cid", [None, 17, -1, True])
def test_unknown_or_ambiguous_card(raw, cid):
    raw["data"]["state"]["combat"]["hand"][0]["cid"] = cid
    assert normalize(raw)["reason"] == "ambiguous_identity"


@pytest.mark.parametrize(
    "key,value",
    [
        ("screen", "MAP"),
        ("version", 15),
        ("multiplayer", {"is_multiplayer": True}),
        ("available_actions", ["end_turn"]),
    ],
)
def test_scope(raw, key, value):
    raw["data"]["state"][key] = value
    assert not normalize(raw)["candidates"]


def test_visual_isolation(raw):
    screen = ScreenEvidence("one")
    with pytest.raises(ValueError):
        Probe("visual", visual=screen, snapshot=lambda: raw)
    with pytest.raises(ValueError):
        Probe("native", visual=screen, snapshot=lambda: raw)
    with pytest.raises(ValueError):
        Probe("hybrid", snapshot=lambda: raw)
    screen.push(frame(1, 10), Signal("blocker"))
    result = Probe("visual", visual=screen, clock_ns=lambda: 11 * MS).observe()
    assert "native" not in result and result["candidates"] == []
    assert result["visual"]["kind"] == "blocker"


def test_hybrid_only_narrows(raw):
    screen = ScreenEvidence("one")

    def run(policy: Policy = "require_marker", now=210):
        return Probe(
            "hybrid", snapshot=lambda: raw, visual=screen, policy=policy, clock_ns=lambda: now * MS
        ).observe()

    assert run()["reason"] == "visual_hold"
    screen.push(frame(1, 110), Signal("ready_marker"))
    assert not run()["candidates"]
    assert not screen.push(frame(1, 111), Signal("ready_marker"))
    assert not run()["candidates"]
    screen.push(frame(2, 120), Signal("ready_marker"))
    assert run()["candidates"] == normalize(raw)["candidates"]
    assert run(now=350)["audit"] == "unaligned"
    assert run(now=530)["visual"]["reason"] == "expired"
    raw["data"]["state"]["combat"]["action_readiness"]["modal_open"] = True
    assert not run()["candidates"]
    raw["data"]["state"]["combat"]["action_readiness"]["modal_open"] = False
    screen.push(frame(3, 130), Signal("blocker"))
    assert not screen.push(frame(2, 115), Signal("ready_marker"))
    assert run()["audit"] == "conflict" and not run()["candidates"]
    assert run("shadow")["candidates"] == normalize(raw)["candidates"]
    with pytest.raises(ValueError):
        screen.push(frame(4, 140, "two"), Signal("ready_marker"))


def test_no_visual_rescue_for_bad_bridge():
    screen = ScreenEvidence("one")
    for seq in (1, 2):
        screen.push(frame(seq, seq), Signal("ready_marker"))
    result = Probe("hybrid", snapshot=dict, visual=screen, clock_ns=lambda: 3 * MS).observe()
    assert result["reason"] == "bridge_unavailable_or_invalid" and not result["candidates"]


def test_pixel_roi_keeps_small_changes_and_abstains():
    black = Image.new("RGB", (4, 4), "black")
    white = Image.new("RGB", (4, 4), "white")
    region = (6, 8, 10, 12)
    detector = TemplateProbe((640, 360), region, black, white)
    image = Image.new("RGB", (640, 360), "black")
    assert detector(image).kind == "ready_marker"
    image.paste(white, region)
    assert detector(image).kind == "blocker"
    image.paste("gray", region)
    assert detector(image).kind == "unknown"
    assert detector(white).kind == "unknown"
    assert TemplateProbe((4, 4), (0, 0, 4, 4), white, white)(white).kind == "unknown"


def test_pack_and_only_one_snapshot(raw):
    calls = []
    pack = create_sts2_pack(Probe("native", snapshot=lambda: calls.append(1) or raw))
    assert run_pack_conformance(pack).ok
    assert not calls
    assert [s.side_effect for s in pack.capability_specs()] == ["read_only"]
    with Session(packs=[pack]) as session:
        actual = session.act("sts2.inspect")
        assert actual.data["result"]["observation"]["reason"] == "available"
    assert calls == [1]


def test_bridge_uses_only_local_get(raw, monkeypatch):
    sent = []

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 3012)

        def request(self, method, path, headers):
            sent.append((method, path))

        def getresponse(self):
            return self

        status = 200

        def read(self, n):
            return json.dumps(raw).encode()

        def close(self):
            pass

    monkeypatch.setattr("patchwork_pack_game_sts2.native.HTTPConnection", Connection)
    client = LocalBridge(3012)
    assert client.snapshot() == raw
    Connection.status = 302
    with pytest.raises(ValueError):
        client.health()
    assert sent == [("GET", "/decision-snapshot"), ("GET", "/health")]


def test_shadow_does_not_prime_agent(raw):
    screen = ScreenEvidence("one")
    screen.push(frame(1, 10), Signal("blocker", "private diagnostic"))
    audits = deque(maxlen=2)
    views = []
    for mode in ("native", "hybrid"):
        probe = Probe(
            mode, snapshot=lambda: raw, visual=screen if mode == "hybrid" else None, clock_ns=lambda: 11 * MS
        )
        with Session(packs=[create_sts2_pack(probe, audits=audits)]) as session:
            views.append(session.act("sts2.inspect").data["result"])
    assert views[0] == views[1] and "private diagnostic" not in json.dumps(views)
    assert len(audits) == 1 and audits[0]["audit"] == "conflict"


def test_delayed_bridge_does_not_use_fresh_but_unpaired_image(raw):
    clock = iter([1 * MS, 300 * MS])
    screen = ScreenEvidence("one")
    for i in (1, 2):
        screen.push(frame(i, 270 + i), Signal("ready_marker"))
    probe = Probe(
        "hybrid", snapshot=lambda: raw, visual=screen, policy="require_marker", clock_ns=lambda: next(clock)
    )
    result = probe.observe()
    assert result["audit"] == "unaligned" and not result["candidates"]


def test_expired_first_confirmation_and_clock_mismatch():
    screen = ScreenEvidence("one")
    for i in (1, 380):
        screen.push(frame(i, i), Signal("ready_marker"))
    assert screen.read(410 * MS)["kind"] == "unknown"
    assert screen.read(350 * MS)["reason"] == "clock_mismatch"
