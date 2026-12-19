"""Offline checks for the STS2 evaluation protocol. No API, game or model."""

import json
from collections import Counter
from pathlib import Path

import pytest

from benchmarks.sts2_study.paired import compare, interval, score
from benchmarks.sts2_study.turns import (
    ARMS,
    Turn,
    certificate,
    describe,
    enumerate_turn,
    export,
    grade,
    packets,
    suite,
)

STUDY = Path(__file__).resolve().parents[1] / "benchmarks" / "sts2_study"


def test_single_pair_order_and_flips() -> None:
    out = compare({"a": 1, "b": 0, "c": 1}, {"c": 1, "b": 1, "a": 0})
    assert (out["both_win"], out["both_fail"], out["gains"], out["regressions"]) == (1, 0, 1, 1)
    assert out["delta_pp"] == 0
    with pytest.raises(ValueError):
        compare({"a": 0}, {"b": 1})


def test_equal_arms_are_not_proof_of_equivalence() -> None:
    lo, hi = interval(0, 0, 4)
    assert lo == pytest.approx(-hi)
    assert hi == pytest.approx(1 - 0.0125**0.25)
    lower, upper = interval(40, 0, 40)
    assert 0 < lower < upper <= 1
    left, right = interval(0, 40, 40)
    assert (left, right) == pytest.approx((-upper, -lower))
    assert interval(143, 91, 1000)[0] == pytest.approx(0.014815, abs=0.000001)


def test_no_discarded_failures_and_protocol_guards(tmp_path: Path) -> None:
    plan = STUDY / "example_schedule.json"
    records = STUDY / "example_results.csv"
    result = score(plan, records)
    assert result["n"] == 4 and result["candidate_wins"] == 2
    assert result["outcomes"]["candidate"] == Counter(win=2, takeover=1, timeout=1)
    text = records.read_text()
    edited = tmp_path / "results.csv"
    for invalid in (
        text.replace("direct", "other"),
        text + text.splitlines()[-1] + "\n",
        "\n".join(text.splitlines()[:-2]),
        text.replace(",loss,", ",missing,"),
    ):
        edited.write_text(invalid)
        with pytest.raises(ValueError):
            score(plan, edited)
    human = tmp_path / "plan.json"
    human.write_text(json.dumps(dict(json.loads(plan.read_text()), cohort="experienced")))
    edited.write_text(text.replace("direct,,", "direct,player1,"))
    with pytest.raises(ValueError, match="independent"):
        score(human, edited)


def test_hand_verifiable_turns() -> None:
    # An attack kills one attacker, a block would still allow lethal.
    t = Turn(2, 1, ("strike", "defend"), ((6, 10),))
    values = dict(enumerate_turn(t))
    assert values == {(): (2, 6), ((0, 0),): (0, 0), ((1, None),): (2, 6)}
    assert certificate(t)["witness"] == ((0, 0),)
    assert certificate(Turn(1, 1, ("defend",), ((2, 6),)))["survival_impossible_this_turn"]
    # Killing a target invalidates follow-up attacks on it. A duplicate card
    # can still hit the other enemy. Stopping early is always enumerated.
    paths = dict(enumerate_turn(Turn(10, 2, ("strike", "strike"), ((5, 1), (6, 1)))))
    assert len(paths) == 9 and ((0, 0), (1, 0)) not in paths and paths[((0, 0), (1, 1))] == (0, 0)


def test_context_suffix_is_paired() -> None:
    samples = {k: v for k, _, v in packets(suite(1, 42), 42)}
    assert samples["long"]["history"] == samples["longer"]["history"][-128:]
    assert samples["last8"]["history"] == samples["long"]["history"][-8:]
    assert not samples["fresh"]["history"]
    assert all(p["current"] == samples["fresh"]["current"] for p in samples.values())


def test_grading_keeps_missing_and_ties(tmp_path: Path) -> None:
    seed = 20261219
    turns = suite(3, seed)
    export(tmp_path / "deck", turns, seed)
    key = json.loads((tmp_path / "deck" / "key.json").read_text())
    answers = {}
    for name, (arm, i) in key["index"].items():
        if arm == "long":
            continue
        if arm == "last8":
            answers[name] = [[False, 0]]
        else:
            values = dict(enumerate_turn(turns[i]))
            optimal = [p for p, v in values.items() if v == min(values.values())]
            answers[name] = json.loads(json.dumps(optimal[-1]))
    result = grade(key, answers)
    assert set(result) == set(ARMS)
    assert result["long"]["lost_vs_fresh"] == result["long"]["missing"] == 3
    assert result["last8"]["invalid"] == 3
    assert result["longer"]["optimal"] == 3


def test_offline_counts() -> None:
    out = describe(suite(64, 20261219))
    assert out["plans"] == 6504
    assert out["forced_deaths"] == 13
    assert out["multiple_first_moves"] == 52
