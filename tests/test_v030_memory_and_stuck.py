"""Tests for 4-Layer MemoryManager and MultiSignalStuckDetector (v0.3.0)."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

import pytest

from patchwork_use.core.gateway import WorldStateStore
from patchwork_use.live.embedding_memory import GeminiEmbedding2Memory
from patchwork_use.memory import (
    EpisodicEntry,
    MemoryManager,
    MultiSignalStuckDetector,
    ObservationSignal,
    SemanticRule,
)


class _FakeSkillRegistry:
    """Minimal procedural provider matching SkillRegistry.search(query)."""

    def __init__(self, skills: list[dict[str, Any]]) -> None:
        self._skills = skills

    def search(self, query: str) -> list[dict[str, Any]]:
        tokens = [t for t in query.lower().split() if t]
        return [
            s
            for s in self._skills
            if all(
                t in f"{s.get('name', '')} {s.get('description', '')}".lower()
                for t in tokens
            )
        ]


def test_memory_manager_four_layer_recall(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    vec_db_path = tmp_path / "vector_memory.sqlite3"

    world = WorldStateStore(dry_run=False)
    world.update(active_hwnd=42, active_window_title="InvoiceApp - Batch Review")
    world.record_event("screen_ready", {"tab": "invoices"})

    embed_mem = GeminiEmbedding2Memory(
        db_path=vec_db_path,
        usage_path=tmp_path / "usage.jsonl",
    )
    embed_mem.seed_known_bug(
        zone="InvoiceApp",
        stage_id="export_csv",
        fixed_bug_id="BUG-404",
        summary="Export CSV dialog freezes when destination folder is read-only",
        dry_run=True,
    )

    skills = _FakeSkillRegistry(
        [
            {"name": "export_csv_batch", "description": "Export approved invoices to CSV"},
            {"name": "archive_mail", "description": "Move read emails to archive"},
        ]
    )

    with MemoryManager(
        db_path,
        world_state=world,
        embedding_memory=embed_mem,
        procedural_provider=skills,
    ) as mem:
        assert mem.fts5_enabled is True

        mem.record_episode(
            EpisodicEntry(
                episode_id="ep-1",
                session_id="sess-1",
                app_name="InvoiceApp",
                summary="Exported 12 invoices to CSV after switching to writable directory",
                outcome="recovered",
                clip_path="clips/ep1.mp4",
                tags=["export", "csv", "dialog"],
                created_at_ms=1_700_000_001_000,
                metadata={"rows": 12},
            )
        )
        mem.record_episode(
            EpisodicEntry(
                episode_id="ep-2",
                session_id="sess-1",
                app_name="MailClient",
                summary="Archived 5 newsletters",
                outcome="success",
                created_at_ms=1_700_000_002_000,
            )
        )

        mem.upsert_rule(
            SemanticRule(
                rule_id="rule-csv-1",
                app_name="InvoiceApp",
                topic="csv export dialog",
                content="Always verify destination folder is writable before clicking Export CSV.",
                confidence=0.95,
                updated_at_ms=1_700_000_010_000,
            )
        )
        mem.upsert_rule(
            SemanticRule(
                rule_id="rule-mail-1",
                app_name="MailClient",
                topic="inbox triage",
                content="Archive newsletters after marking read.",
                confidence=0.8,
                updated_at_ms=1_700_000_011_000,
            )
        )

        recalled = mem.recall("export csv", app_name="InvoiceApp")

        # Layer 1: Working Memory
        assert recalled["working"]["active_hwnd"] == 42
        assert recalled["working"]["active_window_title"] == "InvoiceApp - Batch Review"
        assert recalled["working"]["revision"] >= 2

        # Layer 2: Procedural Memory
        assert len(recalled["procedural_skills"]) == 1
        assert recalled["procedural_skills"][0]["name"] == "export_csv_batch"

        # Layer 3: Semantic Memory (FTS5)
        assert len(recalled["semantic_rules"]) == 1
        assert recalled["semantic_rules"][0]["rule_id"] == "rule-csv-1"
        assert recalled["semantic_rules"][0]["confidence"] == pytest.approx(0.95)

        # Layer 4: Episodic Memory (keyword + vector match)
        ep_ids = [e["episode_id"] for e in recalled["similar_episodes"]]
        assert "ep-1" in ep_ids
        assert any(eid.startswith("vec-") for eid in ep_ids)


def test_memory_manager_persistence_across_reopen_and_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "persistent_memory.sqlite3"

    with MemoryManager(db_path) as mem:
        mem.record_episode(
            EpisodicEntry(
                episode_id="ep-persist-1",
                session_id="s-10",
                app_name="StudioIDE",
                summary="Build succeeded after clearing build cache",
                outcome="success",
                tags=["build", "cache"],
                created_at_ms=1_700_000_100_000,
            )
        )
        mem.upsert_rule(
            SemanticRule(
                rule_id="rule-build-1",
                app_name="StudioIDE",
                topic="incremental build",
                content="Clear build cache when linker reports stale symbols.",
                confidence=0.9,
                updated_at_ms=1_700_000_100_500,
            )
        )
        # Update existing rule in place
        mem.upsert_rule(
            SemanticRule(
                rule_id="rule-build-1",
                app_name="StudioIDE",
                topic="incremental build",
                content="Clear build cache and rerun cmake when linker reports stale symbols.",
                confidence=0.98,
                updated_at_ms=1_700_000_101_000,
            )
        )

    # Verify WAL journal mode on disk
    conn = sqlite3.connect(str(db_path))
    try:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    finally:
        conn.close()
    assert str(journal_mode).lower() == "wal"

    # Reopen and verify full durability + FTS5 index consistency
    with MemoryManager(db_path) as reopened:
        recent = reopened.recent_episodes(app_name="StudioIDE", limit=5)
        assert len(recent) == 1
        assert recent[0].episode_id == "ep-persist-1"
        assert recent[0].tags == ["build", "cache"]

        rules = reopened.query_rules("cmake stale symbols", app_name="StudioIDE", limit=5)
        assert len(rules) == 1
        assert rules[0].rule_id == "rule-build-1"
        assert rules[0].confidence == pytest.approx(0.98)
        assert "cmake" in rules[0].content

        # Verify LIKE fallback still works cleanly when FTS5 is disabled
        reopened._fts5_enabled = False
        fallback_rules = reopened.query_rules("stale symbols", app_name="StudioIDE", limit=5)
        assert len(fallback_rules) == 1
        assert fallback_rules[0].rule_id == "rule-build-1"


def test_memory_manager_invalid_outcome_raises(tmp_path: Path) -> None:
    with MemoryManager(tmp_path / "err.sqlite3") as mem:
        with pytest.raises(ValueError, match="Invalid episode outcome"):
            mem.record_episode(
                EpisodicEntry(
                    episode_id="bad-1",
                    session_id="s-1",
                    app_name="DemoApp",
                    summary="Unknown status",
                    outcome="invalid_status",  # type: ignore[arg-type]
                )
            )


def test_stuck_detector_progressing() -> None:
    detector = MultiSignalStuckDetector(window_size=4, visual_cosine_threshold=0.96, min_repeat_actions=3)

    v1 = detector.observe(
        ObservationSignal(
            visual_cosine=0.72,
            ui_tree_hash="hash-1",
            action_signature="click_next",
            telemetry_delta_count=1,
        )
    )
    v2 = detector.observe(
        ObservationSignal(
            visual_cosine=0.65,
            ui_tree_hash="hash-2",
            action_signature="click_next",
            telemetry_delta_count=2,
        )
    )
    assert v1.classification == "PROGRESSING"
    assert v1.stuck is False
    assert v2.classification == "PROGRESSING"
    assert v2.stuck is False


def test_stuck_detector_normal_wait_no_false_alarm() -> None:
    detector = MultiSignalStuckDetector(window_size=4, visual_cosine_threshold=0.96, min_repeat_actions=3)

    for _ in range(5):
        verdict = detector.observe(
            ObservationSignal(
                visual_cosine=0.995,
                ui_tree_hash="spinner-hash",
                action_signature="wait",
                telemetry_delta_count=0,
                waiting_state=True,
                step_progress_changed=False,
                note="compiling_artifacts",
            )
        )
        assert verdict.classification == "NORMAL_WAIT"
        assert verdict.stuck is False
        assert verdict.score < 0.5


def test_stuck_detector_repetitive_work_no_false_alarm() -> None:
    detector = MultiSignalStuckDetector(window_size=4, visual_cosine_threshold=0.96, min_repeat_actions=3)

    # Batch processing on visually identical table rows with positive telemetry deltas
    for _ in range(5):
        verdict = detector.observe(
            ObservationSignal(
                visual_cosine=0.985,
                ui_tree_hash="batch-grid-hash",
                action_signature="click_approve_row",
                telemetry_delta_count=1,
                waiting_state=False,
                step_progress_changed=False,
            )
        )
        assert verdict.classification == "REPETITIVE_WORK"
        assert verdict.stuck is False

    # Also verify step_progress_changed=True prevents false alarm even when telemetry_delta_count=0
    detector.reset()
    for _ in range(4):
        verdict = detector.observe(
            ObservationSignal(
                visual_cosine=0.99,
                ui_tree_hash="wizard-step-hash",
                action_signature="click_continue",
                telemetry_delta_count=0,
                waiting_state=False,
                step_progress_changed=True,
            )
        )
        assert verdict.classification == "REPETITIVE_WORK"
        assert verdict.stuck is False


def test_stuck_detector_genuine_stuck_loop_and_reset() -> None:
    detector = MultiSignalStuckDetector(window_size=4, visual_cosine_threshold=0.96, min_repeat_actions=3)

    # Initial normal step, followed by 3 identical non-progressing attempts
    v0 = detector.observe(
        ObservationSignal(
            visual_cosine=0.50,
            ui_tree_hash="page-a",
            action_signature="open_modal",
            telemetry_delta_count=1,
        )
    )
    assert v0.classification == "PROGRESSING"
    assert v0.stuck is False

    v1 = detector.observe(
        ObservationSignal(
            visual_cosine=0.98,
            ui_tree_hash="modal-err",
            action_signature="click_submit",
            telemetry_delta_count=0,
        )
    )
    assert v1.stuck is False

    v2 = detector.observe(
        ObservationSignal(
            visual_cosine=0.99,
            ui_tree_hash="modal-err",
            action_signature="click_submit",
            telemetry_delta_count=0,
        )
    )
    assert v2.stuck is False

    v3 = detector.observe(
        ObservationSignal(
            visual_cosine=0.995,
            ui_tree_hash="modal-err",
            action_signature="click_submit",
            telemetry_delta_count=0,
        )
    )
    assert v3.classification == "STUCK_LOOP"
    assert v3.stuck is True
    assert v3.score >= 0.85
    assert v3.window_size == 4
    assert any("repeated_action:click_submitx3" in r for r in v3.reasons)

    # Reset clears history
    detector.reset()
    v_after_reset = detector.observe(
        ObservationSignal(
            visual_cosine=0.99,
            ui_tree_hash="modal-err",
            action_signature="click_submit",
            telemetry_delta_count=0,
        )
    )
    assert v_after_reset.stuck is False
    assert v_after_reset.window_size == 1
