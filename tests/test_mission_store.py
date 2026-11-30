"""Unit tests for canonical SQLite MissionStore, state machine, completion gate, and projections."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agf_orchestrator.mission_models import MissionStatus, MissionTaskStatus
from agf_orchestrator.mission_store import MissionStore, MissionStoreError, redact_secrets


def test_mission_lifecycle_and_objective_completion_gate(tmp_path: Path) -> None:
    store = MissionStore(tmp_path)
    mission = store.create_mission(
        objective="Build calculator with token=sk-12345678901234567890",
        repository="/tmp/repo",
        allowed_paths=["calc.py"],
        acceptance_criteria=["pytest passes"],
    )
    assert mission.status == MissionStatus.CREATED
    assert mission.budget_eur == 0.0
    assert "sk-12345678901234567890" not in mission.objective
    assert "[REDACTED]" in mission.objective

    with pytest.raises(MissionStoreError, match="budget must be 0.0"):
        store.create_mission(objective="paid", repository="/tmp/repo", budget_eur=5.0)

    store.transition(mission.mission_id, MissionStatus.PLANNING, reason="start planning")
    store.transition(mission.mission_id, MissionStatus.READY, reason="plan ready")
    store.transition(mission.mission_id, MissionStatus.RUNNING, reason="executing")
    store.upsert_task(
        mission.mission_id,
        task_id="t1",
        title="Implement calc",
        status=MissionTaskStatus.IN_PROGRESS,
    )
    store.transition(mission.mission_id, MissionStatus.VERIFYING, reason="verifying")

    # Cannot complete while task incomplete and no test evidence
    with pytest.raises(MissionStoreError, match="without objective evidence"):
        store.transition(mission.mission_id, MissionStatus.COMPLETE, reason="self-report")

    # Complete task but still fail if test evidence is FAIL
    store.upsert_task(
        mission.mission_id,
        task_id="t1",
        title="Implement calc",
        status=MissionTaskStatus.COMPLETE,
    )
    store.record_evidence(mission.mission_id, kind="test", passed=False, summary="1 failed")
    with pytest.raises(MissionStoreError, match="failing verification evidence"):
        store.transition(mission.mission_id, MissionStatus.COMPLETE, reason="tests failing")

    # Green tests do not satisfy an unbound criterion.
    store.record_evidence(mission.mission_id, kind="test", passed=True, summary="4 passed")
    with pytest.raises(MissionStoreError, match="mandatory criterion c01 is missing"):
        store.transition(mission.mission_id, MissionStatus.COMPLETE, reason="verified")


def test_checkpoints_and_readonly_projections(tmp_path: Path) -> None:
    store = MissionStore(tmp_path)
    mission = store.create_mission(
        objective="Export projections",
        repository="/tmp/repo",
        acceptance_criteria=["all projections written"],
    )
    store.upsert_task(
        mission.mission_id,
        task_id="t1",
        title="Write module",
        status=MissionTaskStatus.COMPLETE,
        assigned_model="ollama/qwen3.5:9b-q4_K_M",
    )
    store.record_decision(
        mission.mission_id,
        title="Use SQLite WAL",
        rationale="Single transactional source of truth",
        actor="architect",
    )
    cp = store.save_checkpoint(mission.mission_id, stage="post-t1", git_head_sha="a" * 40)
    assert store.latest_checkpoint(mission.mission_id).checkpoint_id == cp.checkpoint_id

    out = store.export_projections(mission.mission_id, tmp_path / "proj")
    for name in (
        "STATE.json",
        "EVIDENCE.json",
        "PLAN.md",
        "TASKS.md",
        "TESTS.md",
        "DECISIONS.md",
        "HANDOFF.md",
    ):
        assert out[name].is_file()
    state = json.loads(out["STATE.json"].read_text(encoding="utf-8"))
    assert state["mission"]["mission_id"] == mission.mission_id
    assert len(state["tasks"]) == 1
    assert "Use SQLite WAL" in out["DECISIONS.md"].read_text(encoding="utf-8")


def test_redact_secrets_masks_tokens() -> None:
    sample = "Authorization: Bearer abcdefghijklmnop and api_key=my_secret_value_123"
    masked = redact_secrets(sample)
    assert "abcdefghijklmnop" not in masked
    assert "my_secret_value_123" not in masked
    assert "[REDACTED]" in masked
