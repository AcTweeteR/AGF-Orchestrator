"""Tests for DAG parallel batch selection and isolated Git worktree execution."""

from __future__ import annotations

import subprocess
from pathlib import Path

from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.parallel_executor import run_parallel_worktree_batch, select_parallel_batch


def test_select_parallel_batch_respects_deps_and_disjoint_paths(tmp_path: Path) -> None:
    store = MissionStore(tmp_path)
    m = store.create_mission(objective="Parallel work", repository=str(tmp_path))
    t1 = store.upsert_task(m.mission_id, task_id="t1", title="A", allowed_paths=["src/a.py"])
    t2 = store.upsert_task(m.mission_id, task_id="t2", title="B", allowed_paths=["src/b.py"])
    t3 = store.upsert_task(m.mission_id, task_id="t3", title="A2", allowed_paths=["src/a.py"])
    t4 = store.upsert_task(
        m.mission_id, task_id="t4", title="Dep", depends_on=["t1"], allowed_paths=["src/c.py"]
    )

    batch = select_parallel_batch([t1, t2, t3, t4], max_workers=3)
    ids = [t.task_id for t in batch]
    assert ids == ["t1", "t2"]


def test_run_parallel_worktree_batch_in_real_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "agf@test.local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF"], check=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )

    store = MissionStore(tmp_path / "state")
    m = store.create_mission(objective="Parallel git worktrees", repository=str(repo))
    store.upsert_task(m.mission_id, task_id="t1", title="Write a", allowed_paths=["a.txt"])
    store.upsert_task(m.mission_id, task_id="t2", title="Write b", allowed_paths=["b.txt"])

    def worker(task, wt: Path):
        (wt / f"{task.task_id}.txt").write_text("ok\n", encoding="utf-8")
        return True, f"wrote {task.task_id}.txt"

    outcomes = run_parallel_worktree_batch(
        store, m.mission_id, repo, worker_fn=worker, max_workers=2
    )
    assert len(outcomes) == 2
    assert all(o.passed for o in outcomes)
    assert len({o.worktree_path for o in outcomes}) == 2
