"""Tests proving real concurrent DAG worktree execution and ordered Git reconciliation."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agf_orchestrator.mission_engine import AutonomousMissionEngine
from agf_orchestrator.mission_models import MissionTask
from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.model_router import ModelRouter, ProviderCandidate


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "par@agf.local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF Par"], check=True)
    (repo / "base.py").write_text("BASE = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_base.py").write_text(
        "from base import BASE\n\ndef test_base():\n    assert BASE == 1\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="executes project tests under macOS Seatbelt")
def test_real_parallel_worktree_execution_overlapping_timestamps(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = MissionStore(state_dir)
    router = ModelRouter(state_dir)
    m = store.create_mission(
        objective="Run disjoint tasks simultaneously",
        repository=str(repo),
        branch="main",
        allowed_paths=["mod_a.py", "mod_b.py", "tests/test_both.py"],
    )
    store.upsert_task(
        m.mission_id,
        task_id="t1",
        title="Mod A",
        description="Write mod_a",
        allowed_paths=("mod_a.py",),
    )
    store.upsert_task(
        m.mission_id,
        task_id="t2",
        title="Mod B",
        description="Write mod_b",
        allowed_paths=("mod_b.py",),
    )
    store.upsert_task(
        m.mission_id,
        task_id="t3",
        title="Test both",
        description="Test mod_a and mod_b",
        depends_on=("t1", "t2"),
        allowed_paths=("tests/test_both.py",),
    )

    barrier = threading.Barrier(2, timeout=5.0)
    records: dict[str, dict] = {}
    lock = threading.Lock()

    def _parallel_adapter(
        cand: ProviderCandidate, task: MissionTask, work_root: Path
    ) -> tuple[bool, str]:
        t_start = time.monotonic()
        tid = threading.get_ident()
        if task.task_id in {"t1", "t2"}:
            # Proves t1 and t2 execute simultaneously: barrier times out if sequential!
            barrier.wait()
            time.sleep(0.05)
        t_end = time.monotonic()
        if task.task_id == "t1":
            (work_root / "mod_a.py").write_text("VAL_A = 10\n", encoding="utf-8")
        elif task.task_id == "t2":
            (work_root / "mod_b.py").write_text("VAL_B = 20\n", encoding="utf-8")
        else:
            (work_root / "tests" / "test_both.py").write_text(
                (
                    'from mod_a import VAL_A\nfrom mod_b import VAL_B\n\ndef test_sum():\n    '
                    'assert VAL_A + VAL_B == 30\n'
                ),
                encoding="utf-8",
            )
        with lock:
            records[task.task_id] = {
                "start": t_start,
                "end": t_end,
                "thread_id": tid,
                "work_root": str(work_root),
            }
        return True, f"done {task.task_id}"

    engine = AutonomousMissionEngine(
        store, router, max_workers=2, adapter_override=_parallel_adapter
    )
    report = engine.run_mission(m.mission_id)
    assert report.final_status == "HUMAN_REQUIRED"
    assert report.tasks_completed == 3
    assert len(report.commits_created) == 3

    # Verify true overlap in execution intervals, distinct threads, and distinct worktrees
    r1, r2 = records["t1"], records["t2"]
    assert r1["thread_id"] != r2["thread_id"]
    assert r1["work_root"] != r2["work_root"]
    assert ".agf-worktrees" in r1["work_root"]
    assert ".agf-worktrees" in r2["work_root"]
    assert max(r1["start"], r2["start"]) < min(r1["end"], r2["end"])

    # Verify reconciled files exist in main repo_root and worktrees were cleaned up
    assert (repo / "mod_a.py").is_file()
    assert (repo / "mod_b.py").is_file()
    assert not Path(r1["work_root"]).exists()
    assert not Path(r2["work_root"]).exists()


def test_reconciliation_preserves_concurrent_human_edit(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    source = repo / "base.py"
    store = MissionStore(tmp_path / "state")
    mid = store.create_mission(
        objective="Change base.py", repository=str(repo), allowed_paths=["base.py"]
    ).mission_id
    store.upsert_task(mid, task_id="edit", title="Edit base", allowed_paths=("base.py",))
    human = "BASE = 1\n# Human edit arrived during the task\n"

    def adapter(candidate, task, work_root):
        (work_root / "base.py").write_text("BASE = 10\n", encoding="utf-8")
        source.write_text(human, encoding="utf-8")
        return True, "wrote candidate code"

    engine = AutonomousMissionEngine(store, ModelRouter(store.state_dir), adapter_override=adapter)
    monkeypatch.setattr(engine, "_run_tests", lambda *args, **kwargs: (True, "1 passed"))
    report = engine.run_mission(mid)
    assert report.final_status == "HUMAN_REQUIRED"
    assert source.read_text(encoding="utf-8") == human
    failure = next(ev for ev in store.list_evidence(mid) if ev.kind == "worktree_reconciliation")
    preserved = Path(failure.details["preserved_checkout"])
    assert (preserved / "base.py").read_text(encoding="utf-8") == "BASE = 10\n"
