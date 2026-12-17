"""Tests for centered corpus-mean stuck detection, delta-z transition memory, and zero-warning NCC."""

from __future__ import annotations

import math
from pathlib import Path
import sqlite3
import threading
import warnings

import numpy as np
from PIL import Image, ImageDraw
import pytest

from patchwork_use.core.distiller import match_patch_ncc
from patchwork_use.live import (
    GeminiEmbedding2Memory,
    TransitionMatch,
    centered_cosine_similarity,
    compute_state_delta,
    cosine_similarity,
    normalize_vector,
    subtract_vectors,
)


def _basis_vectors(dim: int = 768) -> tuple[list[float], list[float], list[float]]:
    """Construct three mutually orthogonal unit vectors in ``R^dim``."""
    bg = [0.0] * dim
    s = [0.0] * dim
    alt = [0.0] * dim
    n_bg = dim - 68
    inv_bg = 1.0 / math.sqrt(n_bg)
    for i in range(n_bg):
        bg[i] = inv_bg
    inv_s = 1.0 / math.sqrt(34)
    for i in range(n_bg, n_bg + 34):
        s[i] = inv_s
    for i in range(n_bg + 34, dim):
        alt[i] = inv_s
    return bg, s, alt


def test_vector_math_helpers_and_opposites() -> None:
    unit = normalize_vector([3.0, 4.0, 0.0])
    assert unit == pytest.approx([0.6, 0.8, 0.0])
    assert normalize_vector([0.0, 0.0, 0.0]) == [0.0, 0.0, 0.0]
    assert normalize_vector([]) == []

    assert subtract_vectors([5.0, 2.0, -1.0], [1.0, 2.0, 3.0]) == pytest.approx([4.0, 0.0, -4.0])
    with pytest.raises(ValueError, match="mismatch"):
        subtract_vectors([1.0, 2.0], [1.0])

    # None mean falls back cleanly to raw cosine
    assert centered_cosine_similarity([1.0, 0.0], [0.0, 1.0], None) == pytest.approx(0.0)
    assert centered_cosine_similarity([1.0, 1.0], [2.0, 2.0], None) == pytest.approx(1.0)

    before = [0.9, 0.1, 0.0]
    after = [0.9, 0.5, 0.3]
    d_fwd = compute_state_delta(before, after, normalize=True)
    d_rev = compute_state_delta(after, before, normalize=True)
    assert math.sqrt(sum(v * v for v in d_fwd)) == pytest.approx(1.0)
    assert cosine_similarity(d_fwd, d_rev) == pytest.approx(-1.0)

    d_raw = compute_state_delta(before, after, normalize=False)
    assert d_raw == pytest.approx([0.0, 0.4, 0.3])
    assert compute_state_delta(before, before, normalize=True) == [0.0, 0.0, 0.0]


def test_static_background_dominance_separation_and_check_stuck_centered(tmp_path: Path) -> None:
    bg, s, _alt = _basis_vectors(768)
    # 92% static UI background + 8% +/- signal (open vs close modal/menu)
    v_open = normalize_vector([0.92 * b + 0.08 * sig for b, sig in zip(bg, s)])
    v_close = normalize_vector([0.92 * b - 0.08 * sig for b, sig in zip(bg, s)])

    raw_cos = cosine_similarity(v_open, v_close)
    assert raw_cos > 0.85
    assert raw_cos >= 0.96  # Naive raw check falsely treats open -> close as stuck

    db_path = tmp_path / "vector_memory.db"
    mem = GeminiEmbedding2Memory(db_path=db_path, usage_path=tmp_path / "usage.json")

    # Before any corpus mean exists, check_stuck_centered falls back to raw threshold
    fallback_stuck, fb_raw, fb_centered = mem.check_stuck_centered(v_close, v_open, zone="menu_zone")
    assert fallback_stuck is True
    assert fb_raw == pytest.approx(raw_cos)
    assert fb_centered == pytest.approx(raw_cos)

    # Accumulate corpus mean over open + close states via Welford updates
    mem.update_corpus_mean("menu_zone", v_open)
    mean_vec = mem.update_corpus_mean("menu_zone", v_close)
    assert len(mean_vec) == 768

    centered_cos = centered_cosine_similarity(v_open, v_close, mean_vec)
    assert centered_cos < 0.0
    assert centered_cos == pytest.approx(-1.0, abs=1e-5)

    # open -> close must NOT be flagged stuck once centered
    stuck_oc, raw_oc, cent_oc = mem.check_stuck_centered(v_close, v_open, zone="menu_zone")
    assert stuck_oc is False
    assert raw_oc > 0.85
    assert cent_oc < 0.0

    # open -> open MUST still be flagged stuck
    stuck_oo, raw_oo, cent_oo = mem.check_stuck_centered(v_open, v_open, zone="menu_zone")
    assert stuck_oo is True
    assert raw_oo == pytest.approx(1.0, abs=1e-5)
    assert cent_oo == pytest.approx(1.0, abs=1e-5)

    # Delta-z opposites have cosine -1.0
    delta_oc = compute_state_delta(v_open, v_close)
    delta_co = compute_state_delta(v_close, v_open)
    assert cosine_similarity(delta_oc, delta_co) == pytest.approx(-1.0, abs=1e-5)


def test_single_sample_corpus_mean_and_thread_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "threaded_mem.db"
    mem = GeminiEmbedding2Memory(db_path=db_path, usage_path=tmp_path / "usage.json")
    assert mem.get_corpus_mean("empty_zone") is None

    v0 = normalize_vector([1.0, 2.0, 3.0, 4.0])
    mem.update_corpus_mean("single_zone", v0)
    stuck, raw_sim, cent_sim = mem.check_stuck_centered(v0, v0, zone="single_zone")
    assert stuck is True
    assert raw_sim == pytest.approx(1.0, abs=1e-5)
    assert cent_sim == pytest.approx(0.0)

    # Multi-threaded Welford updates must preserve exact sample count and mean
    vectors = [[float(i), float(i * 2), 1.0, -float(i)] for i in range(1, 25)]
    errors: list[BaseException] = []

    def worker(vec: list[float]) -> None:
        try:
            mem.update_corpus_mean("concurrent_zone", vec)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(v,)) for v in vectors]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    expected_mean = [sum(v[idx] for v in vectors) / len(vectors) for idx in range(4)]
    actual_mean = mem.get_corpus_mean("concurrent_zone")
    assert actual_mean is not None
    assert actual_mean == pytest.approx(expected_mean, abs=1e-4)

    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT count, dim FROM corpus_means WHERE zone = ?",
            ("concurrent_zone",),
        ).fetchone()
    assert row == (len(vectors), 4)


def test_record_transition_search_and_sqlite_persistence_across_reopen(tmp_path: Path) -> None:
    bg, s, alt = _basis_vectors(768)
    v_idle = normalize_vector([0.92 * b for b in bg])
    v_open = normalize_vector([0.92 * b + 0.08 * sig for b, sig in zip(bg, s)])
    v_close = normalize_vector([0.92 * b - 0.08 * sig for b, sig in zip(bg, s)])
    v_battle = normalize_vector([0.92 * b + 0.08 * a for b, a in zip(bg, alt)])

    db_path = tmp_path / "persistent_mem.db"
    usage_path = tmp_path / "usage.json"
    mem1 = GeminiEmbedding2Memory(db_path=db_path, usage_path=usage_path)

    # Ensure existing memory_entries API continues working alongside new tables
    bug_id = mem1.seed_known_bug(
        zone="gf2",
        stage_id="S1",
        fixed_bug_id="GF2-001",
        summary="Shop modal failed to close on ESC",
        dry_run=True,
    )
    assert bug_id >= 1

    mem1.update_corpus_mean("gf2", v_idle)
    mem1.update_corpus_mean("gf2", v_open)
    mem1.update_corpus_mean("gf2", v_close)

    tid_open = mem1.record_transition(
        v_idle,
        v_open,
        zone="gf2",
        action_label="click_open_bag",
        stage_id="S2",
        summary="Opened inventory drawer",
        outcome_ok=True,
        meta={"attempt": 1},
    )
    tid_close = mem1.record_transition(
        v_open,
        v_close,
        zone="gf2",
        action_label="click_close_bag",
        stage_id="S2",
        summary="Closed inventory drawer",
        outcome_ok=False,
    )
    tid_other = mem1.record_transition(
        v_idle,
        v_battle,
        zone="ba",
        action_label="enter_stage",
        stage_id="S3",
        summary="Entered combat stage",
        outcome_ok=True,
    )
    assert tid_open >= 1
    assert tid_close > tid_open
    assert tid_other > tid_close

    # Reopen from disk in a new GeminiEmbedding2Memory instance
    mem2 = GeminiEmbedding2Memory(db_path=db_path, usage_path=usage_path)
    persisted_mean = mem2.get_corpus_mean("gf2")
    assert persisted_mean is not None
    assert len(persisted_mean) == 768

    query_delta = compute_state_delta(v_idle, v_open)
    matches = mem2.search_similar_transitions(query_delta, zone="gf2", top_k=5, min_similarity=0.5)
    assert len(matches) == 1
    match = matches[0]
    assert isinstance(match, TransitionMatch)
    assert match.transition_id == tid_open
    assert match.zone == "gf2"
    assert match.action_label == "click_open_bag"
    assert match.stage_id == "S2"
    assert match.summary == "Opened inventory drawer"
    assert match.outcome_ok is True
    assert match.similarity == pytest.approx(1.0, abs=1e-4)

    as_dict = match.to_dict()
    assert as_dict["transition_id"] == tid_open
    assert as_dict["action_label"] == "click_open_bag"
    assert as_dict["outcome_ok"] is True

    # Negative-similarity transition is excluded by default min_similarity=0.0, included if lowered
    all_gf2 = mem2.search_similar_transitions(query_delta, zone="gf2", top_k=5, min_similarity=-1.0)
    assert [m.transition_id for m in all_gf2] == [tid_open, tid_close]
    assert all_gf2[1].similarity < -0.5

    # Cross-zone query without zone filter finds ba transition too
    ba_delta = compute_state_delta(v_idle, v_battle)
    cross_matches = mem2.search_similar_transitions(ba_delta, zone=None, top_k=2, min_similarity=0.5)
    assert len(cross_matches) == 1
    assert cross_matches[0].zone == "ba"
    assert cross_matches[0].transition_id == tid_other

    # Verify memory_entries table remains intact after reopening
    mem_hits = mem2.search_similar(
        mem2.embed_text("Shop modal failed to close on ESC", dry_run=True)[0],
        zone="gf2",
        only_anomalies=True,
    )
    assert len(mem_hits) == 1
    assert mem_hits[0].fixed_bug_id == "GF2-001"


def test_match_patch_ncc_flat_images_emit_zero_warnings() -> None:
    flat_img = Image.new("RGB", (160, 120), color=(64, 64, 64))
    flat_patch = Image.new("RGB", (32, 32), color=(64, 64, 64))

    # Non-flat textured patch against a completely flat image triggers denom == 0 in FFT branch
    rng = np.random.default_rng(123)
    tex_arr = rng.integers(0, 255, size=(32, 32, 3), dtype=np.uint8)
    textured_patch = Image.fromarray(tex_arr, mode="RGB")

    # Partially flat image with a small textured patch in bottom-right
    partial_img = Image.new("RGB", (160, 120), color=(40, 40, 40))
    draw = ImageDraw.Draw(partial_img)
    draw.rectangle((100, 70, 140, 110), fill=(220, 220, 220), outline=(10, 10, 10), width=3)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)

        matched_tex, score_tex, cx_tex, cy_tex = match_patch_ncc(flat_img, textured_patch)
        matched_flat, score_flat, cx_flat, cy_flat = match_patch_ncc(flat_img, flat_patch)
        matched_part, score_part, cx_part, cy_part = match_patch_ncc(partial_img, textured_patch)

    runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert runtime_warnings == []
    assert matched_tex is False
    assert score_tex == pytest.approx(0.0)
    assert 0 <= cx_tex <= 1000 and 0 <= cy_tex <= 1000
    assert matched_flat is True
    assert score_flat == pytest.approx(1.0)
    assert 0 <= cx_flat <= 1000 and 0 <= cy_flat <= 1000
    assert isinstance(matched_part, bool)
    assert -1.0 <= score_part <= 1.0
    assert 0 <= cx_part <= 1000 and 0 <= cy_part <= 1000
