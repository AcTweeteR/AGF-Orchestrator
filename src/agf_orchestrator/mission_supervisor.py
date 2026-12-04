"""Persistent Process Supervisor & Abandoned Mission Auto-Recovery for AGF v2."""

from __future__ import annotations

import fcntl
import os
import subprocess
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from .mission_engine import AutonomousMissionEngine
from .mission_models import MissionStatus, MissionTaskStatus
from .mission_store import MissionStore
from .model_router import ModelRouter
from .process_safety import is_verified_worker_alive, terminate_verified_worker


class DuplicateSupervisorError(RuntimeError):
    """Raised when a second MissionSupervisor instance tries to acquire the same state_dir lock."""


class MissionSupervisor:
    """Single-instance supervisor with fcntl.flock locking and abandoned mission recovery."""

    RECOVERABLE_STATUSES = frozenset(
        {
            MissionStatus.PLANNING,
            MissionStatus.RUNNING,
            MissionStatus.TESTING,
            MissionStatus.REVIEWING,
            MissionStatus.CORRECTING,
            MissionStatus.VERIFYING,
            MissionStatus.RETRYING,
        }
    )

    def __init__(
        self,
        state_dir: str | Path,
        *,
        max_recovery_cycles: int = 3,
        stale_seconds: float = 120.0,
        engine_factory: Callable[[MissionStore, ModelRouter], AutonomousMissionEngine]
        | None = None,
    ):
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.supervisor_lock_path = self.state_dir / "supervisor.lock"
        self.max_recovery_cycles = max(1, max_recovery_cycles)
        self.stale_seconds = stale_seconds
        self._lock_owner: tuple[int, int] | None = None
        self.engine_factory = engine_factory or (lambda s, r: AutonomousMissionEngine(s, r))
        self.store = MissionStore(self.state_dir)
        self.router = ModelRouter(self.state_dir)

    @contextmanager
    def acquire_supervisor_lock(self) -> Iterator[None]:
        """Acquire non-blocking exclusive fcntl.flock for the supervisor process."""
        fh = self.supervisor_lock_path.open("a+", encoding="utf-8")
        try:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise DuplicateSupervisorError(
                    f"another MissionSupervisor is already active on {self.state_dir}"
                ) from exc
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
            self._lock_owner = (os.getpid(), threading.get_ident())
            try:
                yield
            finally:
                self._lock_owner = None
        finally:
            fh.close()

    def mission_lock(self, mission_id: str):
        return self.store.mission_lock(mission_id)

    def _checkout_is_clean(self, mission, tasks) -> bool:
        repo = Path(mission.repository)
        if not (repo / ".git").exists():
            return False
        paths = set(mission.allowed_paths) | {path for task in tasks for path in task.allowed_paths}
        pathspecs = [f":(literal){path}" for path in sorted(paths)]
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "--no-optional-locks",
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--no-renames",
                "--",
                *pathspecs,
                ":(exclude).agf-worktrees",
            ],
            capture_output=True,
            timeout=15,
        )
        return proc.returncode == 0 and not proc.stdout

    def recover_abandoned_missions(self, *, auto_resume: bool = True) -> list[dict[str, Any]]:
        """Reuse the lock of the live daemon or take it for a standalone recovery."""
        if self._lock_owner != (os.getpid(), threading.get_ident()):
            with self.acquire_supervisor_lock():
                return self._recover_locked(auto_resume)
        return self._recover_locked(auto_resume)

    def _terminate_stale_worker(self, mission_id: str) -> None:
        worker = self.store.get_active_worker(mission_id)
        if not worker or not worker["heartbeat_at"]:
            return
        try:
            updated = datetime.fromisoformat(worker["heartbeat_at"])
            if updated.tzinfo is None:
                return
        except ValueError:
            return
        if (datetime.now(UTC) - updated).total_seconds() < self.stale_seconds:
            return
        if is_verified_worker_alive(worker):
            terminate_verified_worker(
                self.store,
                mission_id,
                "verified worker heartbeat expired",
                worker_id=worker["worker_id"],
                observed_heartbeat=worker["heartbeat_at"],
            )

    def _recover_locked(self, auto_resume: bool) -> list[dict[str, Any]]:
        recovered: list[dict[str, Any]] = []
        for candidate in self.store.list_missions(limit=-1):
            if candidate.status not in self.RECOVERABLE_STATUSES:
                continue
            mid = candidate.mission_id
            self._terminate_stale_worker(mid)
            with self.mission_lock(mid) as locked:
                if not locked:
                    continue
                mission = self.store.get_mission(mid)
                if mission.status not in self.RECOVERABLE_STATUSES:
                    continue
                active_worker = self.store.get_active_worker(mid)
                if active_worker and is_verified_worker_alive(active_worker):
                    continue
                tasks = self.store.list_tasks(mid)
                interrupted = [
                    task
                    for task in tasks
                    if task.status
                    in {
                        MissionTaskStatus.IN_PROGRESS,
                        MissionTaskStatus.TESTING,
                        MissionTaskStatus.REVIEWING,
                    }
                ]
                if (
                    mission.status == MissionStatus.RETRYING
                    and not active_worker
                    and not interrupted
                ):
                    continue
                prior_recoveries = sum(
                    event["event_type"] == "SUPERVISOR_AUTO_RECOVERY"
                    for event in self.store.list_events(mid, limit=-1)
                )
                if active_worker:
                    self.store.finish_worker(
                        active_worker["worker_id"],
                        status="LOST",
                        last_error="worker exited or its identity changed",
                    )
                if not self._checkout_is_clean(mission, tasks):
                    self.store.transition(
                        mid,
                        MissionStatus.HUMAN_REQUIRED,
                        reason="recovery preserved changes in the checkout",
                    )
                    recovered.append(
                        {
                            "mission_id": mid,
                            "action": "halted_dirty_checkout",
                            "final_status": "HUMAN_REQUIRED",
                        }
                    )
                    continue
                # Git and SQLite cannot commit atomically. Do not redo a task
                # whose commit reached the repository before its task row did.
                uncertain = False
                for task in interrupted:
                    proc = subprocess.run(
                        [
                            "git",
                            "-C",
                            mission.repository,
                            "log",
                            "-1",
                            "--format=%H",
                            "--fixed-strings",
                            f"--grep=agf({mid}): {task.task_id} - ",
                        ],
                        capture_output=True,
                        timeout=15,
                    )
                    if proc.returncode != 0 or proc.stdout.strip():
                        uncertain = True
                        break
                if uncertain:
                    self.store.transition(
                        mid,
                        MissionStatus.HUMAN_REQUIRED,
                        reason=(
                            "interrupted task may already have a Git commit; "
                            "reconcile before retry"
                        ),
                    )
                    recovered.append(
                        {
                            "mission_id": mid,
                            "action": "halted_unreconciled_commit",
                            "final_status": "HUMAN_REQUIRED",
                        }
                    )
                    continue
                if prior_recoveries >= self.max_recovery_cycles:
                    self.store.transition(
                        mid,
                        MissionStatus.HUMAN_REQUIRED,
                        reason=f"max recovery cycles ({self.max_recovery_cycles}) reached",
                    )
                    recovered.append(
                        {
                            "mission_id": mid,
                            "action": "halted_max_recovery_cycles",
                            "final_status": MissionStatus.HUMAN_REQUIRED.value,
                        }
                    )
                    continue
                if mission.status != MissionStatus.RETRYING:
                    self.store.transition(
                        mid, MissionStatus.RETRYING, reason="recovering interrupted worker"
                    )
                reset_tasks = []
                for task in interrupted:
                    self.store.upsert_task(
                        mid,
                        task_id=task.task_id,
                        title=task.title,
                        description=task.description,
                        status=MissionTaskStatus.PENDING,
                        depends_on=task.depends_on,
                        allowed_paths=task.allowed_paths,
                        worktree_path=task.worktree_path,
                        attempt=task.attempt,
                        error="reset by MissionSupervisor after worker interruption",
                    )
                    reset_tasks.append(task.task_id)
                with self.store._connect() as conn:
                    conn.execute(
                        """INSERT INTO mission_events
                           (mission_id, event_type, payload_json, created_at)
                           VALUES (?, 'SUPERVISOR_AUTO_RECOVERY', ?, ?)""",
                        (
                            mid,
                            f'{{"reset_tasks": {len(reset_tasks)}}}',
                            datetime.now(UTC).isoformat(timespec="seconds"),
                        ),
                    )
            entry: dict[str, Any] = {
                "mission_id": mid,
                "reset_tasks": reset_tasks,
                "action": "recovered",
            }
            if auto_resume:
                engine = self.engine_factory(self.store, self.router)
                report = engine.run_mission(mid)
                entry.update(
                    final_status=report.final_status,
                    tasks_completed=report.tasks_completed,
                    tasks_total=report.tasks_total,
                )
            recovered.append(entry)
        return recovered
