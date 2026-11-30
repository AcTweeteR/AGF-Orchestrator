"""Antigravity ToS-compliant persistent-state handoff export and result import.

Never extracts OAuth tokens, never wraps agy CLI, and never proxies Google AI Pro.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .mission_models import MissionStatus, MissionTaskStatus
from .mission_store import MissionStore, MissionStoreError, redact_secrets


@dataclass(frozen=True)
class HandoffPackage:
    mission_id: str
    bundle_path: Path
    prompt_path: Path
    goal_prompt: str


def build_antigravity_goal_prompt(store: MissionStore, mission_id: str) -> str:
    """Build a self-contained /goal prompt for the user to run in Antigravity."""
    mission = store.get_mission(mission_id)
    tasks = store.list_tasks(mission_id)
    pending = [t for t in tasks if t.status != MissionTaskStatus.COMPLETE]
    cp = store.latest_checkpoint(mission_id)
    lines = [
        f"/goal Continue AGF mission `{mission.mission_id}`",
        "",
        f"Repository: `{mission.repository}` (branch `{mission.branch}`)",
        f"Allowed paths: {', '.join(mission.allowed_paths) or '(unrestricted)'}",
        "Budget policy: 0.00 EUR additional API cost (fail-closed)",
        "",
        "## Objective",
        mission.objective,
        "",
        "## Remaining Tasks",
        *(
            [f"- `{t.task_id}`: {t.title} — {t.description}" for t in pending]
            or ["- Verify and finalize mission"]
        ),
        "",
        "## Acceptance Criteria",
        *([f"- {c}" for c in mission.acceptance_criteria] or ["- All relevant tests pass"]),
        "",
        f"Latest checkpoint: {cp.checkpoint_id if cp else 'none'} "
        f""
        f"(HEAD: {cp.git_head_sha if cp else 'unknown'})",
        (
            'When finished, export a JSON result file with `mission_id`, '
            '`completed_task_ids`, `test_passed`, `summary`, and `git_head_sha` for AGF '
            'import.'
        ),
    ]
    return redact_secrets("\n".join(lines))


def export_handoff_package(
    store: MissionStore,
    mission_id: str,
    *,
    out_dir: str | Path | None = None,
) -> HandoffPackage:
    """Save checkpoint, generate /goal handoff bundle, and transition to HANDOFF_REQUIRED."""
    mission = store.get_mission(mission_id)
    if mission.status not in {
        MissionStatus.HANDOFF_REQUIRED,
        MissionStatus.COMPLETE,
        MissionStatus.CANCELLED,
    }:
        store.transition(
            mission_id,
            MissionStatus.HANDOFF_REQUIRED,
            reason="exported handoff package for Antigravity",
        )
    cp = store.save_checkpoint(mission_id, stage="antigravity-handoff")
    target_dir = Path(out_dir) if out_dir else (store.state_dir / "handoffs" / mission_id)
    target_dir.mkdir(parents=True, exist_ok=True)

    goal_prompt = build_antigravity_goal_prompt(store, mission_id)
    prompt_path = target_dir / "ANTIGRAVITY_GOAL_PROMPT.md"
    prompt_path.write_text(goal_prompt, encoding="utf-8")

    bundle = {
        "schema_version": 1,
        "mission": store.get_mission(mission_id).to_dict(),
        "tasks": [t.to_dict() for t in store.list_tasks(mission_id)],
        "checkpoint": cp.to_dict(),
        "goal_prompt": goal_prompt,
    }
    bundle_path = target_dir / "handoff_bundle.json"
    bundle_path.write_text(json.dumps(bundle, indent=2, sort_keys=True), encoding="utf-8")
    return HandoffPackage(
        mission_id=mission_id,
        bundle_path=bundle_path,
        prompt_path=prompt_path,
        goal_prompt=goal_prompt,
    )


def import_handoff_result(
    store: MissionStore,
    mission_id: str,
    result_path: str | Path,
) -> dict[str, Any]:
    """Validate and reconcile an external Antigravity result into canonical MissionStore."""
    mission = store.get_mission(mission_id)
    if mission.status != MissionStatus.HANDOFF_REQUIRED:
        raise MissionStoreError(
            f"mission {mission_id} is {mission.status.value}, expected HANDOFF_REQUIRED"
        )
    payload = json.loads(Path(result_path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("mission_id") != mission_id:
        raise MissionStoreError("handoff result mission_id mismatch")

    completed_ids = payload.get("completed_task_ids") or []
    for tid in completed_ids:
        task = store.get_task(mission_id, str(tid))
        store.upsert_task(
            mission_id,
            task_id=task.task_id,
            title=task.title,
            description=task.description,
            status=MissionTaskStatus.COMPLETE,
            depends_on=task.depends_on,
            allowed_paths=task.allowed_paths,
            assigned_agent="antigravity-handoff",
            attempt=task.attempt + 1,
        )

    test_passed = bool(payload.get("test_passed", False))
    summary = redact_secrets(str(payload.get("summary") or "Antigravity handoff result imported"))
    store.record_evidence(
        mission_id,
        kind="verification",
        passed=test_passed,
        summary=summary,
        details={"source": "antigravity_handoff", "git_head_sha": payload.get("git_head_sha")},
    )
    store.save_checkpoint(
        mission_id,
        stage="antigravity-handoff-imported",
        git_head_sha=payload.get("git_head_sha"),
    )
    updated = store.transition(
        mission_id,
        MissionStatus.VERIFYING,
        reason="imported Antigravity handoff result",
        actor="antigravity-handoff",
    )
    return {"mission_id": mission_id, "status": updated.status.value, "test_passed": test_passed}
