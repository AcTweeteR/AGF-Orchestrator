"""Safe DAG parallel executor with disjoint allowed_paths locking and isolated Git worktrees."""

from __future__ import annotations

import re
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .mission_models import MissionTask, MissionTaskStatus
from .mission_store import MissionStore


def available_memory_gb() -> float:
    (
        'Estimate available/reclaimable RAM in GB on macOS using vm_stat (defaults to 8.0 if '
        'unknown).'
    )
    try:
        out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=2.0).stdout
        page_m = re.search(r"page size of (\d+) bytes", out)
        page_size = int(page_m.group(1)) if page_m else 16384
        pages = 0
        for key in ("Pages free", "Pages inactive", "Pages speculative"):
            m = re.search(rf"{key}:\s+(\d+)\.", out)
            if m:
                pages += int(m.group(1))
        if pages > 0:
            return round((pages * page_size) / (1024**3), 2)
    except Exception:
        pass
    return 8.0


def compute_adaptive_workers(requested_workers: int, batch_size: int) -> int:
    """Adapt concurrency to M1 Pro 16GB RAM so local memory is never saturated."""
    capped = max(1, min(int(requested_workers), int(batch_size), 3))
    if capped <= 1:
        return 1
    avail = available_memory_gb()
    if avail < 0.35:
        return 1
    if avail < 1.5:
        return min(capped, 2)
    return capped


@dataclass(frozen=True)
class ParallelTaskOutcome:
    task_id: str
    passed: bool
    worktree_path: Path
    branch_name: str
    summary: str


def _paths_overlap(paths_a: tuple[str, ...], paths_b: tuple[str, ...]) -> bool:
    if not paths_a or not paths_b:
        return True  # Unrestricted paths cannot run concurrently safely
    set_a = {p.strip("/") for p in paths_a}
    set_b = {p.strip("/") for p in paths_b}
    for a in set_a:
        for b in set_b:
            if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return True
    return False


def select_parallel_batch(tasks: list[MissionTask], *, max_workers: int = 2) -> list[MissionTask]:
    """Select up to max_workers READY/PENDING tasks with satisfied deps and disjoint paths."""
    completed = {t.task_id for t in tasks if t.status == MissionTaskStatus.COMPLETE}
    eligible = [
        t
        for t in tasks
        if t.status in {MissionTaskStatus.PENDING, MissionTaskStatus.FAILED}
        and all(dep in completed for dep in t.depends_on)
    ]
    batch: list[MissionTask] = []
    for candidate in sorted(eligible, key=lambda task: not task.title.startswith("[PRIORITY]")):
        if len(batch) >= max(1, min(max_workers, 3)):
            break
        if any(_paths_overlap(candidate.allowed_paths, chosen.allowed_paths) for chosen in batch):
            continue
        batch.append(candidate)
    return batch


def run_parallel_worktree_batch(
    store: MissionStore,
    mission_id: str,
    repo_root: Path,
    *,
    worker_fn: Callable[[MissionTask, Path], tuple[bool, str]],
    max_workers: int = 2,
    worktree_base: Path | None = None,
) -> list[ParallelTaskOutcome]:
    """Execute a disjoint batch of tasks in isolated Git worktrees."""
    tasks = store.list_tasks(mission_id)
    batch = select_parallel_batch(tasks, max_workers=max_workers)
    if not batch:
        return []

    base_dir = worktree_base or (repo_root / ".agf-worktrees" / mission_id)
    base_dir.mkdir(parents=True, exist_ok=True)
    outcomes: list[ParallelTaskOutcome] = []

    def _run_one(task: MissionTask) -> ParallelTaskOutcome:
        wt_path = base_dir / task.task_id
        branch = f"agf/{mission_id}/{task.task_id}"
        if wt_path.exists():
            subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_path)],
                capture_output=True,
                text=True,
            )
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "-B", branch, str(wt_path), "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
        store.upsert_task(
            mission_id,
            task_id=task.task_id,
            title=task.title,
            description=task.description,
            status=MissionTaskStatus.IN_PROGRESS,
            depends_on=task.depends_on,
            allowed_paths=task.allowed_paths,
            worktree_path=str(wt_path),
            attempt=task.attempt + 1,
        )
        ok, summary = worker_fn(task, wt_path)
        return ParallelTaskOutcome(task.task_id, ok, wt_path, branch, summary)

    with ThreadPoolExecutor(max_workers=len(batch)) as pool:
        futures = {pool.submit(_run_one, t): t for t in batch}
        for fut in as_completed(futures):
            task = futures[fut]
            outcome = fut.result()
            outcomes.append(outcome)
            store.upsert_task(
                mission_id,
                task_id=task.task_id,
                title=task.title,
                description=task.description,
                status=MissionTaskStatus.COMPLETE if outcome.passed else MissionTaskStatus.FAILED,
                depends_on=task.depends_on,
                allowed_paths=task.allowed_paths,
                worktree_path=str(outcome.worktree_path),
                attempt=task.attempt + 1,
                error=None if outcome.passed else outcome.summary,
            )
    return outcomes
