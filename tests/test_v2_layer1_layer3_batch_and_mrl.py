"""Offline unit tests for Patchwork-Use Layer 1 batch/escalation/Swiss & Layer 3 MRL/clustering upgrades."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import patchwork_use.live as live_pkg
from patchwork_use.live.decision_engine import (
    EscalatedDecisionResult,
    GeminiDecision2Engine,
    SwissComparisonResult,
    make_image_part,
    make_text_part,
    record_v2_api_usage,
)
from patchwork_use.live.embedding_memory import (
    GeminiEmbedding2Memory,
    cluster_near_duplicates,
    match_centered_prototypes,
    truncate_and_normalize,
)


class _StubDecisionClient:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

        class _Decisions:
            def __init__(self, outer: _StubDecisionClient) -> None:
                self._outer = outer

            def create(self, *, model: str, input: Any, questions: dict[str, Any]) -> dict[str, Any]:
                req = {"model": model, "input": input, "questions": questions}
                self._outer.calls.append(req)
                return self._outer._handler(req)

        self.decisions = _Decisions(self)


class _StubEmbedClient:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

        class _Models:
            def __init__(self, outer: _StubEmbedClient) -> None:
                self._outer = outer

            def embed_content(self, *, model: str, contents: Any, config: Any) -> dict[str, Any]:
                req = {"model": model, "contents": contents, "config": config}
                self._outer.calls.append(req)
                return self._outer._handler(req)

        self.models = _Models(self)


def test_lazy_exports_include_new_layer1_and_layer3_symbols() -> None:
    expected = [
        "EscalatedDecisionResult",
        "SwissComparisonResult",
        "truncate_and_normalize",
        "match_centered_prototypes",
        "cluster_near_duplicates",
    ]
    for sym in expected:
        assert sym in live_pkg.__all__
        assert getattr(live_pkg, sym) is not None


def test_record_v2_api_usage_retries_windows_permission_error(tmp_path: Path) -> None:
    usage_path = tmp_path / "usage.json"
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: Any, dst: Any) -> None:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise PermissionError("simulated AV lock")
        real_replace(src, dst)

    with patch("patchwork_use.live.decision_engine.os.replace", side_effect=flaky_replace):
        ev = record_v2_api_usage(usage_path, model="gemini-decision-2", tier_used="free", ok=True, latency_ms=12.5)
    assert ev["ok"] is True
    assert attempts["count"] == 3
    loaded = json.loads(usage_path.read_text(encoding="utf-8"))
    assert loaded["total_calls"] == 1
    assert loaded["ok_calls"] == 1


def test_evaluate_with_escalation_lazy_pass_and_small_subject_recovery(tmp_path: Path) -> None:
    usage_path = tmp_path / "usage.json"

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        # Distinguish pass1 (high) vs pass2 (ultra_high) by image block resolution.
        res = next((b.get("resolution") for b in req["input"] if b.get("type") == "image"), None)
        tag = next((b.get("text") for b in req["input"] if b.get("type") == "text"), "")
        if tag == "clean_item":
            return {"answers": {"g_eyes": {"type": "noul", "noul": 0.95}}}
        if tag == "gray_item":
            p = 0.45 if res == "high" else 0.91
            return {"answers": {"g_eyes": {"type": "noul", "noul": p}}}
        if tag == "small_face_false_reject":
            p = 0.18 if res == "high" else 0.89
            return {"answers": {"g_eyes": {"type": "noul", "noul": p}}}
        raise RuntimeError("transient 503 error on pass2")

    stub = _StubDecisionClient(handler)
    eng = GeminiDecision2Engine(usage_path=usage_path, client_factory=lambda _t: stub)
    qs = {"g_eyes": {"type": "noul", "instructions": "Eyes correct?"}}

    # 1. Clean pass -> builder never called.
    called = {"n": 0}

    def build_p2() -> list[dict[str, Any]]:
        called["n"] += 1
        return [make_text_part("clean_item"), make_image_part(b"hi", resolution="ultra_high")]

    r_clean = eng.evaluate_with_escalation(
        [make_text_part("clean_item"), make_image_part(b"lo", resolution="high")],
        qs,
        escalate_parts_builder=build_p2,
        gates=["g_eyes"],
        free_only=True,
    )
    assert isinstance(r_clean, EscalatedDecisionResult)
    assert r_clean.escalated is False
    assert r_clean.routing.action == "pass"
    assert called["n"] == 0

    # 2. Gray item -> auto escalates to pass2 and passes.
    r_gray = eng.evaluate_with_escalation(
        [make_text_part("gray_item"), make_image_part(b"lo", resolution="high")],
        qs,
        escalate_parts_builder=lambda: [make_text_part("gray_item"), make_image_part(b"hi", resolution="ultra_high")],
        gates=["g_eyes"],
        free_only=True,
    )
    assert r_gray.escalated is True
    assert r_gray.pass1.answers["g_eyes"]["noul"] == pytest.approx(0.45)
    assert r_gray.final.answers["g_eyes"]["noul"] == pytest.approx(0.91)
    assert r_gray.routing.action == "pass"

    # 3. Extra predicate recovers small-face item even when pass1 < 0.25.
    r_small = eng.evaluate_with_escalation(
        [make_text_part("small_face_false_reject"), make_image_part(b"lo", resolution="high")],
        qs,
        escalate_parts_builder=lambda: [
            make_text_part("small_face_false_reject"),
            make_image_part(b"hi", resolution="ultra_high"),
        ],
        gates=["g_eyes"],
        extra_escalate_predicate=lambda res, _rt: "small_face_override"
        if res.answers["g_eyes"]["noul"] < 0.70
        else False,
        free_only=True,
    )
    assert r_small.escalated is True
    assert "small_face_override" in r_small.escalate_reason
    assert r_small.routing.action == "pass"


def test_evaluate_decision_batch_concurrency_and_checkpoint_resume(tmp_path: Path) -> None:
    ckpt = tmp_path / "batch_ckpt.jsonl"
    usage_path = tmp_path / "usage.json"
    invoked_ids: list[str] = []

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        iid = req["input"][0]["text"]
        invoked_ids.append(iid)
        if iid == "item_fail_once" and invoked_ids.count(iid) == 1:
            raise ValueError("simulated non-transient error")
        return {
            "answers": {"g_ok": {"type": "noul", "noul": 0.9}},
            "usage": {"total_input_tokens": 120, "total_output_tokens": 12},
        }

    stub = _StubDecisionClient(handler)
    eng = GeminiDecision2Engine(usage_path=usage_path, client_factory=lambda _t: stub)
    qs = {"g_ok": "Is it ok?"}

    items = [
        {"item_id": "item_1", "input_parts": lambda: [make_text_part("item_1")], "questions": qs},
        {"item_id": "item_2", "input_parts": [make_text_part("item_2")], "questions": qs},
        {"item_id": "item_fail_once", "input_parts": [make_text_part("item_fail_once")], "questions": qs},
    ]
    res1 = eng.evaluate_decision_batch(items, max_workers=3, free_only=True, max_retries=0, checkpoint_path=ckpt)
    assert res1["item_1"].ok is True
    assert res1["item_2"].ok is True
    assert res1["item_fail_once"].ok is False
    assert len(stub.calls) == 3

    # Second run resumes from checkpoint: item_1 & item_2 skipped, only item_fail_once + item_3 called.
    items2 = items + [{"item_id": "item_3", "input_parts": [make_text_part("item_3")], "questions": qs}]
    res2 = eng.evaluate_decision_batch(items2, max_workers=2, free_only=True, max_retries=0, checkpoint_path=ckpt)
    assert all(res2[k].ok for k in ("item_1", "item_2", "item_fail_once", "item_3"))
    assert len(stub.calls) == 5  # +2 calls only (item_fail_once & item_3)


def test_run_swiss_comparison_recovers_global_ordering(tmp_path: Path) -> None:
    usage_path = tmp_path / "usage.json"
    true_strength = {f"cand_{i}": float(10 - i) for i in range(8)}

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        # Parse slot -> cand_id mapping from text parts.
        slot_to_cid: dict[str, str] = {}
        cur_slot = ""
        for blk in req["input"]:
            txt = blk.get("text", "")
            if txt.startswith("=== CARD_") and txt.endswith(" ==="):
                cur_slot = txt.replace("===", "").strip()
            elif txt.startswith("id=") and cur_slot:
                slot_to_cid[cur_slot] = txt[3:]
        # Softmax over true_strength for best, negative true_strength for worst.
        exps_b = {s: math.exp(true_strength[c] * 0.6) for s, c in slot_to_cid.items()}
        zb = sum(exps_b.values())
        probs_b = {s: v / zb for s, v in exps_b.items()}
        probs_b["tie_indistinguishable"] = 0.0

        exps_w = {s: math.exp(-true_strength[c] * 0.6) for s, c in slot_to_cid.items()}
        zw = sum(exps_w.values())
        probs_w = {s: v / zw for s, v in exps_w.items()}
        probs_w["tie_indistinguishable"] = 0.0

        return {
            "answers": {
                "best_overall": {"type": "choice", "choice": max(probs_b, key=lambda k: probs_b[k]), "probabilities": probs_b},
                "worst_overall": {"type": "choice", "choice": max(probs_w, key=lambda k: probs_w[k]), "probabilities": probs_w},
            },
            "usage": {"total_input_tokens": 400, "total_output_tokens": 20},
        }

    stub = _StubDecisionClient(handler)
    eng = GeminiDecision2Engine(usage_path=usage_path, client_factory=lambda _t: stub)
    # Shuffle initial order.
    order = ["cand_5", "cand_1", "cand_7", "cand_0", "cand_4", "cand_2", "cand_6", "cand_3"]
    cands = [(cid, [make_text_part(f"id={cid}")]) for cid in order]

    sw = eng.run_swiss_comparison(cands, rounds=2, group_size=4, shift_mode="reverse_2", free_only=True)
    assert isinstance(sw, SwissComparisonResult)
    assert sw.ok is True
    assert sw.rounds_completed == 2
    assert sw.total_matches == 4
    assert sw.total_calls == 8  # 4 matches * 2 reverse_2 passes
    top3 = [r["candidate_id"] for r in sw.ranking[:3]]
    assert top3 == ["cand_0", "cand_1", "cand_2"]
    # Round 2 groups should not be identical to Round 1 groups.
    r0_sets = {tuple(sorted(m["candidates"])) for m in sw.matches if m["round"] == 0}
    r1_sets = {tuple(sorted(m["candidates"])) for m in sw.matches if m["round"] == 1}
    assert r0_sets != r1_sets


def test_layer3_mrl_centered_prototypes_and_duplicate_clustering() -> None:
    # 1. truncate_and_normalize
    v = [3.0, 4.0, 10.0, 20.0]
    t2 = truncate_and_normalize(v, 2)
    assert len(t2) == 2
    assert t2[0] == pytest.approx(0.6)
    assert t2[1] == pytest.approx(0.8)
    with pytest.raises(ValueError):
        truncate_and_normalize(v, 0)
    with pytest.raises(ValueError):
        truncate_and_normalize(v, 10)

    # 2. match_centered_prototypes expands margin on anisotropic vectors sharing a strong common offset.
    offset = [10.0, 10.0, 0.0, 0.0]
    proto_a = [offset[0] + 1.0, offset[1], 1.0, 0.0]
    proto_b = [offset[0] + 1.0, offset[1], -1.0, 0.0]
    query_a = [offset[0] + 1.0, offset[1], 0.95, 0.05]
    raw_res = match_centered_prototypes(query_a, {"A": proto_a, "B": proto_b}, mean_vec=None)
    ctr_res = match_centered_prototypes(query_a, {"A": proto_a, "B": proto_b}, mean_vec=offset)
    assert raw_res["best_class"] == "A"
    assert ctr_res["best_class"] == "A"
    assert ctr_res["margin"] > raw_res["margin"] * 5.0

    # 3. cluster_near_duplicates
    vecs = {
        "a1": [1.0, 0.01, 0.0, 0.0],
        "a2": [1.0, 0.02, 0.0, 0.0],
        "b1": [0.0, 1.0, 0.0, 0.0],
        "c1": [0.0, 0.0, 1.0, 0.0],
        "c2": [0.0, 0.0, 0.99, 0.05],
    }
    clusters = cluster_near_duplicates(vecs, threshold=0.90, centered=False)
    assert clusters == [["a1", "a2"], ["c1", "c2"], ["b1"]]


def test_embedding_memory_free_only_and_embed_image_visual(tmp_path: Path) -> None:
    db_path = tmp_path / "mem.db"
    usage_path = tmp_path / "usage.json"
    paid_accessed = {"flag": False}
    attempts = {"n": 0}

    def free_handler(req: dict[str, Any]) -> dict[str, Any]:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("429 RESOURCE_EXHAUSTED transient rate limit")
        return {"embeddings": [{"values": [0.5, 0.5, 0.5, 0.5]}]}

    stub_free = _StubEmbedClient(free_handler)

    def factory(tier: str) -> Any:
        if tier == "paid":
            paid_accessed["flag"] = True
            raise AssertionError("Paid tier must not be accessed when free_only=True")
        return stub_free

    with GeminiEmbedding2Memory(
        db_path,
        usage_path=usage_path,
        output_dimensionality=4,
        client_factory=factory,
        timeout_s=25.0,
    ) as mem:
        assert mem.timeout_s == 25.0
        # 1. Dry-run visual embed
        v_dry, meta_dry = mem.embed_image_visual(b"\xff\xd8\xff\xd9", dry_run=True)
        assert len(v_dry) == 4
        assert meta_dry["dry_run"] is True

        # 2. Live mock with free_only=True retries transient 429 on free tier and prefixes visual hint.
        v_live, meta_live = mem.embed_image_visual(
            b"\xff\xd8\xff\xd9",
            visual_hint="picture of subject without OCR drift",
            free_only=True,
            max_retries=1,
            retry_backoff_s=0.01,
        )
        assert v_live == [0.5, 0.5, 0.5, 0.5]
        assert meta_live["tier_used"] == "free"
        assert paid_accessed["flag"] is False
        assert attempts["n"] == 2
        assert stub_free.calls[-1]["contents"][0] == "picture of subject without OCR drift"

        # 3. Exhausted free retries under free_only=True raises without touching paid.
        def always_429(req: dict[str, Any]) -> dict[str, Any]:
            del req
            raise RuntimeError("429 RESOURCE_EXHAUSTED")

        stub_free._handler = always_429
        with pytest.raises(RuntimeError, match="429"):
            mem.embed_text("hello", free_only=True, max_retries=0)
        assert paid_accessed["flag"] is False
