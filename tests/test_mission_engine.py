(
    'Tests for AutonomousMissionEngine: end-to-end execution, fallback, escalation, and '
    '7-phase review.'
)

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from agf_orchestrator.mission_engine import AutonomousMissionEngine
from agf_orchestrator.mission_models import MissionStatus
from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.model_router import ModelRouter


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "eng@agf.local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF Engine"], check=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="executes project tests under macOS Seatbelt")
def test_autonomous_mission_engine_runs_tasks_commits_and_verifies(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = MissionStore(tmp_path / "state")
    router = ModelRouter(tmp_path / "state")
    m = store.create_mission(
        objective="Build greeter with pytest",
        repository=str(repo),
        allowed_paths=["greeter.py", "test_greeter.py"],
        acceptance_criteria=["pytest passes"],
    )
    store.upsert_task(
        m.mission_id,
        task_id="t1",
        title="Implement greeter",
        description="Write greeter.py",
        allowed_paths=["greeter.py"],
    )
    store.upsert_task(
        m.mission_id,
        task_id="t2",
        title="Add unit test",
        description="Write test_greeter.py",
        depends_on=["t1"],
        allowed_paths=["test_greeter.py"],
    )

    def fake_adapter(cand, task, wt: Path):
        if task.task_id == "t1":
            (wt / "greeter.py").write_text(
                "def greet(name: str) -> str:\n    return f'Hello, {name}'\n", encoding="utf-8"
            )
        else:
            (wt / "test_greeter.py").write_text(
                (
                    "from greeter import greet\n\ndef test_greet():\n    assert greet('AGF') == "
                    "'Hello, AGF'\n"
                ),
                encoding="utf-8",
            )
        return True, f"done {task.task_id}"

    engine = AutonomousMissionEngine(store, router, adapter_override=fake_adapter)
    report = engine.run_mission(m.mission_id)
    assert report.final_status == MissionStatus.HUMAN_REQUIRED.value
    assert report.tasks_completed == 2
    assert len(report.commits_created) == 2
    assert report.additional_cost_eur == 0.0


def test_plan_mission_allowed_paths_never_widens_scope(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def x():\n    return 1\n", encoding="utf-8")
    (repo / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET=1\n", encoding="utf-8")
    (repo / "src" / "link.py").symlink_to(outside)

    store = MissionStore(tmp_path / "state")
    router = ModelRouter(tmp_path / "state")
    for p in list(router.candidates):
        router.disable_provider(p.provider_id)

    m1 = store.create_mission(
        objective="Inspect .env and src/app.py and src/link.py",
        repository=str(repo),
        allowed_paths=["src/app.py"],
    )
    tasks1 = AutonomousMissionEngine(store, router).plan_mission(m1.mission_id)
    assert all(p == "src/app.py" for t in tasks1 for p in t.allowed_paths)

    m2 = store.create_mission(
        objective="Inspect .env and src/app.py and src/link.py",
        repository=str(repo),
        metadata={"authorized_allowed_paths": ["src/app.py"]},
    )
    tasks2 = AutonomousMissionEngine(store, router).plan_mission(m2.mission_id)
    assert all(p == "src/app.py" for t in tasks2 for p in t.allowed_paths)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Seatbelt even without tests")
def test_mission_without_test_files_exits_verifying_with_missing_independent_review(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = MissionStore(tmp_path / "state")
    router = ModelRouter(tmp_path / "state")
    m = store.create_mission(
        objective="Update README.md cleanly",
        repository=str(repo),
        allowed_paths=["README.md"],
    )
    store.upsert_task(
        m.mission_id,
        task_id="t01",
        title="Update README.md",
        description="Update README",
        allowed_paths=["README.md"],
    )

    def fake_adapter(cand, task, wt: Path):
        (wt / "README.md").write_text("# Updated\n", encoding="utf-8")
        return True, "updated README"

    report = AutonomousMissionEngine(store, router, adapter_override=fake_adapter).run_mission(
        m.mission_id
    )
    assert report.final_status == MissionStatus.HUMAN_REQUIRED.value
    assert store.get_mission(m.mission_id).status == MissionStatus.HUMAN_REQUIRED
