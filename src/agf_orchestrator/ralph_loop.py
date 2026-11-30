"""Subordinate Ralph Loop engine (inspired by umputun/ralphex) under AGF MissionStore."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .mission_models import MissionStatus, MissionTaskStatus
from .mission_store import MissionStore


def resolve_ralphex_executable() -> str | None:
    return shutil.which("ralphex")


@dataclass(frozen=True)
class RalphIterationResult:
    iteration: int
    task_id: str
    passed: bool
    changed_files: tuple[str, ...]
    summary: str
    stalemate_triggered: bool = False


class RalphLoopRunner:
    """Fresh-context autonomous task loop subordinate to AGF MissionStore."""

    def __init__(
        self,
        store: MissionStore,
        *,
        max_iterations: int = 8,
        review_patience: int = 2,
    ):
        self.store = store
        self.max_iterations = max(1, max_iterations)
        self.review_patience = max(1, review_patience)

    def run_mission_loop(
        self,
        mission_id: str,
        *,
        execute_fn: Callable[[str, str, int], tuple[bool, tuple[str, ...], str]],
        validate_fn: Callable[[], tuple[bool, str]],
        commit_fn: Callable[[str], str | None] | None = None,
    ) -> list[RalphIterationResult]:
        """Run bounded fresh-context iterations until tasks complete or stalemate triggers."""
        mission = self.store.get_mission(mission_id)
        if mission.status in {MissionStatus.CREATED, MissionStatus.PLANNING, MissionStatus.READY}:
            if mission.status == MissionStatus.CREATED:
                self.store.transition(mission_id, MissionStatus.READY, reason="ralph_loop start")
            self.store.transition(mission_id, MissionStatus.RUNNING, reason="ralph_loop executing")

        results: list[RalphIterationResult] = []
        no_progress_streak = 0

        for iteration in range(1, self.max_iterations + 1):
            tasks = self.store.list_tasks(mission_id)
            pending = [t for t in tasks if t.status != MissionTaskStatus.COMPLETE]
            if not pending:
                break

            task = pending[0]
            self.store.upsert_task(
                mission_id,
                task_id=task.task_id,
                title=task.title,
                description=task.description,
                status=MissionTaskStatus.IN_PROGRESS,
                depends_on=task.depends_on,
                allowed_paths=task.allowed_paths,
                attempt=task.attempt + 1,
            )

            ok_exec, changed, summary = execute_fn(task.task_id, task.description, iteration)
            ok_val, val_summary = validate_fn() if ok_exec else (False, summary)
            passed = ok_exec and ok_val

            self.store.record_evidence(
                mission_id,
                kind="test",
                passed=passed,
                summary=f"iter {iteration} ({task.task_id}): {val_summary}",
                details={"iteration": iteration, "task_id": task.task_id, "changed": list(changed)},
            )

            if passed:
                no_progress_streak = 0
                head_sha = (
                    commit_fn(f"agf({mission_id}): complete {task.task_id}") if commit_fn else None
                )
                self.store.upsert_task(
                    mission_id,
                    task_id=task.task_id,
                    title=task.title,
                    description=task.description,
                    status=MissionTaskStatus.COMPLETE,
                    depends_on=task.depends_on,
                    allowed_paths=task.allowed_paths,
                    attempt=task.attempt + 1,
                )
                self.store.save_checkpoint(
                    mission_id, stage=f"ralph-iter-{iteration}", git_head_sha=head_sha
                )
                results.append(
                    RalphIterationResult(iteration, task.task_id, True, changed, val_summary)
                )
            else:
                if not changed:
                    no_progress_streak += 1
                else:
                    no_progress_streak = 0
                self.store.upsert_task(
                    mission_id,
                    task_id=task.task_id,
                    title=task.title,
                    description=task.description,
                    status=MissionTaskStatus.FAILED,
                    depends_on=task.depends_on,
                    allowed_paths=task.allowed_paths,
                    attempt=task.attempt + 1,
                    error=val_summary,
                )
                stalemate = no_progress_streak >= self.review_patience
                results.append(
                    RalphIterationResult(
                        iteration,
                        task.task_id,
                        False,
                        changed,
                        val_summary,
                        stalemate_triggered=stalemate,
                    )
                )
                if stalemate:
                    self.store.transition(
                        mission_id,
                        MissionStatus.HUMAN_REQUIRED,
                        reason=(
                            'ralph_loop stalemate after '
                            f'{no_progress_streak}'
                            ' no-progress iterations'
                        ),
                    )
                    break

        return results


def run_ralphex_cli(
    plan_path: Path, repository: Path, *, use_codex: bool = True, timeout: float = 600.0
) -> subprocess.CompletedProcess[str]:
    exe = resolve_ralphex_executable()
    if not exe:
        raise FileNotFoundError("ralphex CLI is not installed")
    cmd = [exe]
    if use_codex:
        cmd.append("--codex")
    cmd.append(str(plan_path))
    return subprocess.run(cmd, cwd=repository, capture_output=True, text=True, timeout=timeout)
