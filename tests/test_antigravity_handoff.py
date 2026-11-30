"""Tests for ToS-compliant Antigravity Handoff export and result import."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agf_orchestrator.antigravity_handoff import export_handoff_package, import_handoff_result
from agf_orchestrator.mission_models import MissionStatus, MissionTaskStatus
from agf_orchestrator.mission_store import MissionStore, MissionStoreError


def test_export_and_import_antigravity_handoff(tmp_path: Path) -> None:
    store = MissionStore(tmp_path)
    m = store.create_mission(
        objective="Refactor parser safely",
        repository=str(tmp_path),
        allowed_paths=["parser.py"],
        acceptance_criteria=["parser tests pass"],
    )
    store.upsert_task(m.mission_id, task_id="t1", title="Fix edge case")
    store.transition(m.mission_id, MissionStatus.READY)

    pkg = export_handoff_package(store, m.mission_id)
    assert pkg.bundle_path.is_file()
    assert pkg.prompt_path.is_file()
    assert f"/goal Continue AGF mission `{m.mission_id}`" in pkg.goal_prompt
    assert store.get_mission(m.mission_id).status == MissionStatus.HANDOFF_REQUIRED

    result_file = tmp_path / "ag_result.json"
    result_file.write_text(
        json.dumps(
            {
                "mission_id": m.mission_id,
                "completed_task_ids": ["t1"],
                "test_passed": True,
                "summary": "Fixed edge case and verified pytest",
                "git_head_sha": "c" * 40,
            }
        ),
        encoding="utf-8",
    )
    imported = import_handoff_result(store, m.mission_id, result_file)
    assert imported["status"] == MissionStatus.VERIFYING.value
    assert store.get_task(m.mission_id, "t1").status == MissionTaskStatus.COMPLETE
    with pytest.raises(MissionStoreError, match="mandatory criterion c01 is missing"):
        store.transition(m.mission_id, MissionStatus.COMPLETE, reason="unverified external result")
