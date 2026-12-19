"""Offline unit tests for Layer 1 Decision 2 general-purpose primitives & debiasing helpers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from patchwork_use.live import (
    TIE_FALLBACK_KEY,
    GeminiDecision2Engine,
    fit_plackett_luce,
    make_image_part,
    make_text_part,
    route_noul_gates,
    summarize_score_answer,
)
from patchwork_use.live.decision_engine import _extract_usage, _serialize_answer, _validate_input_payload


class _FakeDecisions:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def create(self, *, model: str, input: Any, questions: dict[str, Any]) -> Any:
        self.calls.append({"model": model, "input": input, "questions": questions})
        return self._handler(model=model, input=input, questions=questions)


class _FakeClient:
    def __init__(self, handler: Any) -> None:
        self.decisions = _FakeDecisions(handler)


def _usage_obj(img_tokens: int = 1100, txt_tokens: int = 300) -> Any:
    return SimpleNamespace(
        input_tokens_by_modality=[
            SimpleNamespace(modality="image", tokens=img_tokens),
            SimpleNamespace(modality="text", tokens=txt_tokens),
        ],
        total_input_tokens=img_tokens + txt_tokens,
        total_output_tokens=0,
    )


def test_serialize_answer_preserves_score_legend_and_usage() -> None:
    raw = SimpleNamespace(
        type="score",
        score=2.6,
        confidence=0.72,
        probabilities={"0": 0.05, "1": 0.1, "2": 0.25, "3": 0.4, "4": 0.2},
        legend={"0": "bad", "1": "weak", "2": "ok", "3": "good", "4": "great"},
    )
    ser = _serialize_answer(raw)
    assert ser["legend"]["0"] == "bad"
    assert ser["legend"]["4"] == "great"
    assert ser["probabilities"]["3"] == pytest.approx(0.4)

    usage = _extract_usage(SimpleNamespace(usage=_usage_obj(2205, 447)))
    assert usage == {
        "image_tokens": 2205,
        "text_tokens": 447,
        "total_input_tokens": 2652,
        "total_output_tokens": 0,
    }


def test_media_resolution_validation_blocks_ultra_high_on_non_image() -> None:
    ok_part = make_image_part(b"abc", mime_type="image/jpeg", resolution="ultra_high")
    assert ok_part["resolution"] == "ultra_high"
    _validate_input_payload([ok_part, make_text_part("hello")])

    with pytest.raises(ValueError, match="image-only"):
        _validate_input_payload([{"type": "video", "mime_type": "video/mp4", "data": "x", "resolution": "ultra_high"}])

    with pytest.raises(ValueError, match="image-only"):
        _validate_input_payload([{"type": "document", "mime_type": "application/pdf", "data": "x", "resolution": "ultra_high"}])

    with pytest.raises(ValueError, match="audio"):
        _validate_input_payload([{"type": "audio", "mime_type": "audio/wav", "data": "x", "resolution": "low"}])

    with pytest.raises(ValueError, match="Unsupported image resolution"):
        make_image_part(b"abc", resolution="mega_high")


def test_free_only_never_invokes_paid_tier_on_429(tmp_path: Path) -> None:
    tiers_called: list[str] = []

    def factory(tier: str) -> _FakeClient:
        tiers_called.append(tier)

        def handler(**_kw: Any) -> Any:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: free quota hit")

        return _FakeClient(handler)

    engine = GeminiDecision2Engine(
        usage_path=tmp_path / "usage.json",
        client_factory=factory,
    )
    res = engine.evaluate_decision(
        [make_image_part(b"img", resolution="high")],
        {"gate_ok": "Is the frame clean?"},
        free_only=True,
        max_retries=1,
        retry_backoff_s=0.0,
    )
    assert res.ok is False
    assert res.tier_used == "free"
    assert "paid" not in tiers_called
    assert tiers_called == ["free"]


def test_evaluate_decision_and_reference_payload_structure(tmp_path: Path) -> None:
    seen_clients: dict[str, _FakeClient] = {}

    def handler(*, model: str, input: Any, questions: dict[str, Any]) -> Any:
        assert model == "gemini-decision-2"
        assert "is_same" in questions
        assert questions["is_same"]["type"] == "noul"
        return SimpleNamespace(
            answers={
                "is_same": SimpleNamespace(type="noul", noul=0.94, confidence=0.94),
                "tier": SimpleNamespace(
                    type="score",
                    score=3.2,
                    confidence=0.71,
                    probabilities={"0": 0.0, "1": 0.05, "2": 0.15, "3": 0.35, "4": 0.45},
                    legend={"0": "bad", "1": "weak", "2": "plain", "3": "good", "4": "great"},
                ),
            },
            usage=_usage_obj(2200, 120),
        )

    def factory(tier: str) -> _FakeClient:
        cli = _FakeClient(handler)
        seen_clients[tier] = cli
        return cli

    engine = GeminiDecision2Engine(usage_path=tmp_path / "usage.json", client_factory=factory)
    res = engine.evaluate_against_reference(
        make_image_part(b"ref", resolution="high"),
        make_image_part(b"cand", resolution="ultra_high"),
        {"is_same": "Same subject?", "tier": {"type": "score", "instructions": "Rate tier.", "criteria": ["0", "1", "2", "3", "4"]}},
        preamble="Compare strictly.",
        free_only=True,
    )
    assert res.ok is True
    assert res.tier_used == "free"
    assert res.usage["total_input_tokens"] == 2320
    assert res.answers["tier"]["legend"]["4"] == "great"
    payload = seen_clients["free"].decisions.calls[0]["input"]
    assert payload[0]["text"] == "Compare strictly."
    assert payload[1]["text"] == "REFERENCE:"
    assert payload[2]["type"] == "image"
    assert payload[3]["text"] == "CANDIDATE:"
    assert payload[4]["resolution"] == "ultra_high"


def test_compare_candidates_neutralizes_position_bias(tmp_path: Path) -> None:
    # True strengths: X=0.90, Y=0.55, Z=0.35, W=0.20
    # Deliberately severe U-shaped slot bias: CARD_D gets +0.40, CARD_B gets -0.25!
    true_strength = {"X": 0.90, "Y": 0.55, "Z": 0.35, "W": 0.20}
    slot_bias_best = {"CARD_A": 0.05, "CARD_B": -0.25, "CARD_C": -0.05, "CARD_D": 0.40}
    slot_bias_worst = {"CARD_A": -0.05, "CARD_B": 0.30, "CARD_C": 0.05, "CARD_D": -0.25}

    def _norm(raw: dict[str, float]) -> dict[str, float]:
        clipped = {k: max(0.01, v) for k, v in raw.items()}
        tot = sum(clipped.values())
        return {k: v / tot for k, v in clipped.items()}

    def biased_handler(*, model: str, input: Any, questions: dict[str, Any]) -> Any:
        # Ensure tie fallback was injected into every comparative choice question
        for q in questions.values():
            assert TIE_FALLBACK_KEY in q["criteria"]

        # Decode slot -> candidate id from text blocks ("=== CARD_X ===" followed by text block holding cid)
        slot_to_cid: dict[str, str] = {}
        i = 0
        while i < len(input):
            blk = input[i]
            if blk.get("type") == "text" and blk["text"].startswith("=== CARD_"):
                slot = blk["text"].strip("= ")
                slot_to_cid[slot] = input[i + 1]["text"]
                i += 2
            else:
                i += 1

        bp_raw = {slot: max(0.02, 0.20 + 0.30 * true_strength[cid] + slot_bias_best[slot]) for slot, cid in slot_to_cid.items()}
        bp_raw[TIE_FALLBACK_KEY] = 0.08
        wp_raw = {slot: max(0.02, 0.20 + 0.30 * (1.0 - true_strength[cid]) + slot_bias_worst[slot]) for slot, cid in slot_to_cid.items()}
        wp_raw[TIE_FALLBACK_KEY] = 0.08
        bp = _norm(bp_raw)
        wp = _norm(wp_raw)
        return SimpleNamespace(
            answers={
                "best_overall": SimpleNamespace(type="choice", choice=max(bp, key=lambda k: bp[k]), confidence=max(bp.values()), probabilities=bp),
                "worst_overall": SimpleNamespace(type="choice", choice=max(wp, key=lambda k: wp[k]), confidence=max(wp.values()), probabilities=wp),
            },
            usage=_usage_obj(0, 200),
        )

    engine = GeminiDecision2Engine(
        usage_path=tmp_path / "usage.json",
        client_factory=lambda _tier: _FakeClient(biased_handler),
    )
    # Put true #1 (X) into cursed CARD_B slot and weakest (W) into favored CARD_D slot!
    cands = [("Y", make_text_part("Y")), ("X", make_text_part("X")), ("Z", make_text_part("Z")), ("W", make_text_part("W"))]

    unbiased_none = engine.compare_candidates(cands, shift_mode="none", free_only=True)
    assert unbiased_none.ok is True
    assert unbiased_none.passes_completed == 1
    # Without debiasing, W wrongly beats X due to CARD_D bias!
    assert unbiased_none.ranking[0]["candidate_id"] == "W"

    debiased_2 = engine.compare_candidates(cands, shift_mode="reverse_2", free_only=True)
    assert debiased_2.ok is True
    assert debiased_2.passes_completed == 2
    assert debiased_2.ranking[0]["candidate_id"] == "X"
    assert debiased_2.ranking[-1]["candidate_id"] == "W"
    assert debiased_2.tie_rate["best_overall"] > 0.0
    assert debiased_2.position_bias_diagnostics["best_overall"]["CARD_D"] > debiased_2.position_bias_diagnostics["best_overall"]["CARD_B"]

    debiased_4 = engine.compare_candidates(cands, shift_mode="circular_full", free_only=True)
    assert debiased_4.ok is True
    assert debiased_4.passes_completed == 4
    assert [r["candidate_id"] for r in debiased_4.ranking] == ["X", "Y", "Z", "W"]
    assert debiased_4.order_flip_rate["best_overall"] == 1.0


def test_plackett_luce_score_stats_and_asymmetric_gate_routing() -> None:
    scores = fit_plackett_luce(
        ["A", "B", "C"],
        [
            ({"A": 0.7, "B": 0.2, "C": 0.1}, {"A": 0.05, "B": 0.25, "C": 0.7}),
            ({"A": 0.65, "B": 0.35}, {"A": 0.2, "B": 0.8}),
        ],
    )
    assert scores["A"] > scores["B"] > scores["C"]

    st = summarize_score_answer(
        {"score": 3.5, "confidence": 0.62, "probabilities": {"0": 0.0, "1": 0.0, "2": 0.2, "3": 0.3, "4": 0.3, "5": 0.2}},
        level_values=[20.0, 40.0, 60.0, 75.0, 88.0, 96.0],
        tail_threshold=4,
    )
    assert st.expected_raw == pytest.approx(3.5)
    assert st.expected_mapped == pytest.approx(80.1)
    assert st.tail_prob == pytest.approx(0.5)
    assert st.spread_confidence == pytest.approx(0.62)
    assert st.max_level_prob == pytest.approx(0.3)

    answers = {
        "g_hair": {"type": "noul", "noul": 0.98},
        "g_eyes": {"type": "noul", "noul": 0.95},
        "g_side": {"type": "noul", "noul": 0.05},  # should be skipped on 3/4 view
        "s_soul": {"type": "score", "score": 3.1, "confidence": 0.55},
    }
    # Skipped gate prevents false auto-reject!
    r_skip = route_noul_gates(answers, ["g_hair", "g_eyes", "g_side"], skip_gates=["g_side"])
    assert r_skip.action == "escalate_gray"
    assert r_skip.skipped_gates == ["g_side"]
    assert r_skip.rejected_gates == []

    # Without skipping, low noul triggers auto_reject
    r_rej = route_noul_gates(answers, ["g_hair", "g_eyes", "g_side"])
    assert r_rej.action == "auto_reject"
    assert r_rej.rejected_gates == ["g_side"]

    # Low spread-aware score confidence escalates even when all gates pass
    r_conf = route_noul_gates(
        answers,
        ["g_hair", "g_eyes"],
        escalate_on_low_score_conf={"s_soul": 0.65},
    )
    assert r_conf.action == "escalate_gray"
    assert any(x.startswith("low_score_conf:s_soul") for x in r_conf.escalation_reasons)

    # Clean high-confidence pass
    r_ok = route_noul_gates(
        answers,
        ["g_hair", "g_eyes"],
        escalate_on_low_score_conf={"s_soul": 0.50},
    )
    assert r_ok.action == "pass"
