"""Tests for subordinate RalphLoopRunner: iteration completion and stalemate detection."""

from __future__ import annotations

from pathlib import Path

from agf_orchestrator.mission_models import MissionStatus, MissionTaskStatus
from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.ralph_loop import RalphLoopRunner


def test_ralph_loop_completes_tasks_and_records_checkpoints(tmp_path: Path) -> None:
    store = MissionStore(tmp_path)
    m = store.create_mission(
        objective="Run Ralph loop",
        repository=str(tmp_path),
        acceptance_criteria=["tests pass"],
    )
    store.upsert_task(m.mission_id, task_id="t1", title="Task 1", description="do t1")
    runner = RalphLoopRunner(store, max_iterations=4, review_patience=2)

    results = runner.run_mission_loop(
        m.mission_id,
        execute_fn=lambda tid, desc, it: (True, ("app.py",), "edited app.py"),
        validate_fn=lambda: (True, "pytest passed"),
        commit_fn=lambda msg: "b" * 40,
    )
    assert len(results) == 1
    assert results[0].passed is True
    assert store.get_task(m.mission_id, "t1").status == MissionTaskStatus.COMPLETE
    assert store.latest_checkpoint(m.mission_id) is not None


def test_ralph_loop_triggers_stalemate_on_no_progress(tmp_path: Path) -> None:
    store = MissionStore(tmp_path)
    m = store.create_mission(objective="Stuck mission", repository=str(tmp_path))
    store.upsert_task(m.mission_id, task_id="t1", title="Hard task")
    runner = RalphLoopRunner(store, max_iterations=5, review_patience=2)

    results = runner.run_mission_loop(
        m.mission_id,
        execute_fn=lambda tid, desc, it: (False, (), "no changes"),
        validate_fn=lambda: (False, "failed"),
    )
    assert len(results) == 2
    assert results[-1].stalemate_triggered is True
    assert store.get_mission(m.mission_id).status == MissionStatus.HUMAN_REQUIRED
