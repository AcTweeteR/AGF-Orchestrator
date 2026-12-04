"""Tests for MissionSupervisor, duplicate locks, and fault-injection recovery."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from agf_orchestrator.mission_engine import AutonomousMissionEngine
from agf_orchestrator.mission_models import MissionStatus, MissionTask, MissionTaskStatus
from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.mission_supervisor import DuplicateSupervisorError, MissionSupervisor
from agf_orchestrator.model_router import ModelRouter, ProviderCandidate


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "sup@agf.local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF Sup"], check=True)
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )


@pytest.mark.parametrize(
    "options",
    [
        {"risk_policy": "critical"},
        {"authorized_agents": []},
        {"branch": "different-branch"},
    ],
)
def test_execution_preflight_blocks_before_provider_and_repository_changes(
    tmp_path, options
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    store = MissionStore(tmp_path / "state")
    mission = store.create_mission(objective="Document add", repository=str(repo), **options)
    store.upsert_task(mission.mission_id, task_id="test", title="Test", allowed_paths=("app.py",))
    router = ModelRouter(store.state_dir, candidates=[])
    result = AutonomousMissionEngine(store, router).run_mission(mission.mission_id)
    assert result.final_status == "HUMAN_REQUIRED"
    assert not store.list_evidence(mission.mission_id)
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]) == before
    assert not (repo / ".agf-worktrees").exists()


def test_duplicate_supervisor_blocked_by_flock(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    sup1 = MissionSupervisor(state_dir)
    sup2 = MissionSupervisor(state_dir)

    with sup1.acquire_supervisor_lock():
        with pytest.raises(DuplicateSupervisorError):
            with sup2.acquire_supervisor_lock():
                pass


def test_supervisor_leaves_active_plan_to_its_planner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agf_orchestrator import mission_engine

    repo = tmp_path / "repo"
    _init_repo(repo)
    supervisor = MissionSupervisor(tmp_path / "state")
    store = supervisor.store
    mission = store.create_mission(
        objective="Document add", repository=str(repo), allowed_paths=["app.py"]
    )
    engine = AutonomousMissionEngine(store, ModelRouter(store.state_dir, candidates=[]))
    scan = mission_engine.scan_repository_inventory
    sweeps = []

    def scan_during_recovery(root):
        assert store.get_mission(mission.mission_id).status == MissionStatus.PLANNING
        sweeps.append(supervisor.recover_abandoned_missions(auto_resume=False))
        return scan(root)

    monkeypatch.setattr(mission_engine, "scan_repository_inventory", scan_during_recovery)
    assert engine.plan_mission(mission.mission_id)
    assert sweeps == [[]]
    assert store.get_mission(mission.mission_id).status == MissionStatus.READY


@pytest.mark.skipif(
    sys.platform != "darwin", reason="executes project tests under macOS Seatbelt"
)
def test_sigkill_crash_and_dirty_worktree_auto_recovered(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    repo = tmp_path / "repo"
    _init_repo(repo)

    store = MissionStore(state_dir)
    m = store.create_mission(
        objective="Crash recovery test",
        repository=str(repo),
        branch="main",
        allowed_paths=["app.py", "mul.py", "tests/test_app.py"],
    )
    store.transition(m.mission_id, MissionStatus.READY, reason="ready")
    store.transition(m.mission_id, MissionStatus.RUNNING, reason="running")
    store.upsert_task(
        m.mission_id,
        task_id="t1",
        title="Add mul module",
        description="Create mul.py",
        status=MissionTaskStatus.IN_PROGRESS,
        allowed_paths=("mul.py",),
    )

    # Simulate a worker crash leaving uncommitted work in a detached worktree.
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    store.touch_heartbeat(m.mission_id, pid=proc.pid)
    detached = tmp_path / "interrupted"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--detach", str(detached)],
        check=True,
        capture_output=True,
    )
    (detached / "mul.py").write_text("PARTIAL_BROKEN_SYNTAX(\n", encoding="utf-8")
    (detached / "app.py").write_text("USER_EDIT\n", encoding="utf-8")
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=5)

    def _adapter(cand: ProviderCandidate, task: MissionTask, root: Path) -> tuple[bool, str]:
        (root / "mul.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
        return True, "implemented mul.py"

    sup = MissionSupervisor(
        state_dir,
        engine_factory=lambda s, r: AutonomousMissionEngine(s, r, adapter_override=_adapter),
    )
    recovered = sup.recover_abandoned_missions(auto_resume=True)
    assert len(recovered) == 1
    assert recovered[0]["final_status"] == "HUMAN_REQUIRED"
    assert recovered[0]["tasks_completed"] == 1
    assert (detached / "app.py").read_text(encoding="utf-8") == "USER_EDIT\n"
    assert (detached / "mul.py").read_text(encoding="utf-8") == "PARTIAL_BROKEN_SYNTAX(\n"
    assert "def add(a, b):" in (repo / "app.py").read_text(encoding="utf-8")


@pytest.mark.skipif(
    sys.platform != "darwin", reason="executes project tests under macOS Seatbelt"
)
def test_controlled_fault_injection_outage_invalid_json_and_failing_test(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = MissionStore(state_dir)
    router = ModelRouter(state_dir)
    m = store.create_mission(
        objective="Fault injection resilience",
        repository=str(repo),
        branch="main",
        allowed_paths=["sub.py", "tests/test_app.py"],
    )
    store.upsert_task(
        m.mission_id,
        task_id="t1",
        title="Add sub.py",
        description="Implement sub(a, b)",
        allowed_paths=("sub.py",),
    )
    store.upsert_task(
        m.mission_id,
        task_id="t2",
        title="Add sub test",
        description="Test sub(a, b)",
        depends_on=("t1",),
        allowed_paths=("tests/test_app.py",),
    )

    calls: list[str] = []

    def _faulty_then_good(
        cand: ProviderCandidate, task: MissionTask, root: Path
    ) -> tuple[bool, str]:
        calls.append(f"{task.task_id}:{cand.provider_id}")
        if task.task_id == "t1" and len(calls) == 1:
            return False, "HTTP 503 provider temporarily unavailable"
        if task.task_id == "t1" and len(calls) == 2:
            raise ValueError("invalid JSON response from model")
        if task.task_id == "t1":
            (root / "sub.py").write_text("def sub(a, b):\n    return a - b\n", encoding="utf-8")
            return True, "ok"
        if task.task_id == "t2" and sum(1 for c in calls if c.startswith("t2:")) == 1:
            # Deliberately write failing test on first attempt
            (root / "tests" / "test_app.py").write_text(
                "from sub import sub\n\ndef test_sub():\n    assert sub(5, 2) == 999\n",
                encoding="utf-8",
            )
            return True, "wrote failing test"
        (root / "tests" / "test_app.py").write_text(
            "from app import add\nfrom sub import sub\n\n"
            "def test_both():\n    assert add(1, 2) == 3\n    assert sub(5, 2) == 3\n",
            encoding="utf-8",
        )
        return True, "fixed test"

    engine = AutonomousMissionEngine(
        store, router, max_task_attempts=4, adapter_override=_faulty_then_good
    )
    report = engine.run_mission(m.mission_id)
    assert report.final_status == "HUMAN_REQUIRED"
    assert report.tasks_completed == 2
    assert report.escalations_triggered >= 1
    assert report.additional_cost_eur == 0.0


@pytest.mark.parametrize(
    "review_response,expected",
    [
        ('{"summary":"looks good"}', "invalid"),
        (
            '{"verdict":"CHANGES_REQUIRED","findings":'
            '[{"severity":"P1","description":"subtract is missing"}],"criteria":[]}',
            "rejected",
        ),
    ],
)
def test_green_existing_suite_cannot_certify_missing_requirement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    review_response: str,
    expected: str,
) -> None:
    from agf_orchestrator import mission_engine

    repo = tmp_path / "repo"
    _init_repo(repo)
    store = MissionStore(tmp_path / "state")
    mid = store.create_mission(
        objective="Implement multiply and subtract",
        repository=str(repo),
        allowed_paths=["mul.py"],
        acceptance_criteria=["A subtract function returns the difference"],
    ).mission_id
    store.upsert_task(
        mid, task_id="implementation", title="Implement arithmetic", allowed_paths=("mul.py",)
    )
    router = ModelRouter(store.state_dir)
    router.candidates = [
        candidate for candidate in router.candidates if candidate.adapter == "ollama"
    ]
    monkeypatch.setattr(
        mission_engine, "_ollama_direct_complete", lambda *args, **kwargs: review_response
    )
    engine = AutonomousMissionEngine(store, router)
    monkeypatch.setattr(
        engine,
        "_invoke_candidate",
        lambda candidate, task, root, *args, **kwargs: (
            bool((root / "mul.py").write_text("def multiply(a, b):\n    return a * b\n")),
            "added multiply only",
        ),
    )
    monkeypatch.setattr(engine, "_run_tests", lambda *args, **kwargs: (True, "1 passed"))
    report = engine.run_mission(mid)
    assert report.final_status == MissionStatus.HUMAN_REQUIRED.value
    assert store.list_criteria(mid)[0]["status"] != "PASS"
    final = [e for e in store.list_evidence(mid) if e.kind == "review_phase_7"][-1]
    assert not final.passed
    assert expected in final.summary.lower()


@pytest.mark.parametrize("forged_witness", [False, True])
def test_full_diff_and_criterion_evidence_are_rechecked_after_correction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forged_witness: bool,
) -> None:
    from agf_orchestrator import mission_engine
    from agf_orchestrator.model_router import TaskTier

    repo = tmp_path / "repo"
    _init_repo(repo)
    store = MissionStore(tmp_path / "state")
    mid = store.create_mission(
        objective="Add multiplication and subtraction",
        repository=str(repo),
        allowed_paths=["mul.py", "sub.py"],
        acceptance_criteria=["Multiply arguments", "Subtract second argument from first"],
        metadata={"preferred_provider": "implementation"},
    ).mission_id
    store.upsert_task(mid, task_id="multiply", title="Multiply", allowed_paths=("mul.py",))
    store.upsert_task(
        mid,
        task_id="subtract",
        title="Subtract",
        depends_on=("multiply",),
        allowed_paths=("sub.py",),
    )
    router = ModelRouter(
        store.state_dir,
        candidates=[
            ProviderCandidate(
                "implementation",
                "ollama",
                "ollama/implementation",
                "local",
                0.0,
                True,
                TaskTier.TIER_3,
                reasoning_score=0.9,
                coding_score=0.9,
            ),
            ProviderCandidate(
                "reviewer", "ollama", "ollama/reviewer", "local", 0.0, True, TaskTier.TIER_3
            ),
        ],
    )
    engine = AutonomousMissionEngine(store, router)
    review_prompts = []

    def execute(candidate, task, root, *args, **kwargs):
        assert candidate.provider_id == "implementation"
        if task.task_id == "multiply":
            (root / "mul.py").write_text("def mul(a, b):\n    return a * b\n")
        else:
            op = "-" if task.task_id.startswith("phase6") else "+"
            (root / "sub.py").write_text(f"def sub(a, b):\n    return a {op} b\n")
        return True, "wrote files"

    def independent(model, prompt, **kwargs):
        import json

        assert model == "ollama/reviewer"
        assert "+    return a * b" in prompt
        review_prompts.append(prompt)
        corrected = "+    return a - b" in prompt
        return json.dumps(
            {
                "verdict": "APPROVE" if corrected else "CHANGES_REQUIRED",
                "findings": []
                if corrected
                else [{"severity": "P1", "description": "Subtract uses addition"}],
                "criteria": [
                    {
                        "criterion_id": "c01",
                        "verdict": "PASS",
                        "reason": "Multiplication implemented",
                        "task_ids": ["multiply"],
                        "evidence": [{"path": "mul.py", "line": 2, "quote": "return a * b"}],
                    },
                    {
                        "criterion_id": "c02",
                        "verdict": "PASS" if corrected else "FAIL",
                        "reason": "Subtraction check",
                        "task_ids": ["subtract"],
                        "evidence": [
                            {
                                "path": "sub.py",
                                "line": 1 if forged_witness else 2,
                                "quote": "return a - b",
                            }
                        ],
                    },
                ],
            }
        )

    monkeypatch.setattr(engine, "_invoke_candidate", execute)
    monkeypatch.setattr(engine, "_run_tests", lambda *args, **kwargs: (True, "1 passed"))
    monkeypatch.setattr(mission_engine, "_ollama_direct_complete", independent)
    report = engine.run_mission(mid)
    assert len(report.commits_created) == 3
    assert len(review_prompts) >= 4
    assert "+    return a + b" in review_prompts[0] and "+    return a - b" in review_prompts[-1]
    final = [ev for ev in store.list_evidence(mid) if ev.kind == "review_verdict_7"]
    assert final[0].passed is False
    assert final[-1].details["execution"] == "EXECUTED"
    assert final[-1].details["verdict"] == "APPROVE"
    assert final[-1].passed is (not forged_witness)
    assert final[0].details["diff_sha256"] != final[-1].details["diff_sha256"]
    first, second = store.list_criteria(mid)
    assert first["status"] == "PASS"
    if forged_witness:
        assert report.final_status == MissionStatus.HUMAN_REQUIRED.value
        assert second["status"] == "NOT_VERIFIED"
    else:
        assert report.final_status == MissionStatus.COMPLETE.value
        assert second["status"] == "PASS"
        assert first["evidence_ids"] != second["evidence_ids"]


def test_stale_heartbeat_only_targets_the_recorded_worker(tmp_path: Path, monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta

    from agf_orchestrator import mission_supervisor

    repo = tmp_path / "repo"
    _init_repo(repo)
    supervisor = MissionSupervisor(tmp_path / "state", stale_seconds=120)
    store = supervisor.store
    mid = store.create_mission(objective="Recover fixture", repository=str(repo)).mission_id
    store.transition(mid, MissionStatus.READY)
    store.transition(mid, MissionStatus.RUNNING)
    store.register_worker(
        mid, worker_id="stale-worker", pid=2345, process_start_token="fixture", uid=os.getuid()
    )
    stale = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    with store._connect() as conn:
        conn.execute(
            "UPDATE mission_workers SET heartbeat_at=? WHERE worker_id='stale-worker'", (stale,)
        )
    checked = []

    def terminate(store, mission_id, reason, *, worker_id, observed_heartbeat):
        checked.append((mission_id, worker_id, observed_heartbeat))
        store.finish_worker(worker_id, status="TERMINATED", last_error=reason)
        return [2345]

    monkeypatch.setattr(mission_supervisor, "is_verified_worker_alive", lambda row: True)
    monkeypatch.setattr(mission_supervisor, "terminate_verified_worker", terminate, raising=False)
    result = supervisor.recover_abandoned_missions(auto_resume=False)
    assert checked == [(mid, "stale-worker", stale)]
    assert result[0]["action"] == "recovered"
    assert store.get_mission(mid).status == MissionStatus.RETRYING


def test_final_review_timeout_resumes_with_alternate_and_preserves_evidence(tmp_path, monkeypatch):
    import json

    from agf_orchestrator import mission_engine
    from agf_orchestrator.mission_engine import AutonomousMissionEngine
    from agf_orchestrator.model_router import ModelRouter, ProviderCandidate, TaskTier

    monkeypatch.delenv("AGF_LOCAL_ONLY", raising=False)
    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    store = MissionStore(state)
    mid = store.create_mission(
        objective="Provide a count in count.py",
        repository=str(repo),
        allowed_paths=["count.py"],
        acceptance_criteria=["Provide count equal to 3"],
        metadata={"preferred_provider": "implementer", "auto_execute": True},
    ).mission_id
    store.upsert_task(mid, task_id="count", title="Provide count", allowed_paths=("count.py",))
    candidates = [
        ProviderCandidate(pid, "ollama", f"ollama/{pid}", "local", 0.0, True, TaskTier.TIER_3)
        for pid in ("implementer", "reviewer-a", "reviewer-b")
    ]
    calls = []
    test_calls = []

    def implement(candidate, task, checkout, *args, **kwargs):
        assert candidate.provider_id == "implementer"
        (checkout / "count.py").write_text("count = 3\n")
        return True, "added count"

    def tests(checkout, *args, **kwargs):
        test_calls.append(checkout)
        return True, "1 passed"

    def review(model, prompt, **kwargs):
        calls.append(model)
        if calls.count("ollama/reviewer-a") > 1 and model == "ollama/reviewer-a":
            raise TimeoutError
        return json.dumps(
            {
                "verdict": "APPROVE",
                "findings": [],
                "criteria": [
                    {
                        "criterion_id": "c01",
                        "verdict": "PASS",
                        "reason": "count is 3",
                        "task_ids": ["count"],
                        "evidence": [{"path": "count.py", "line": 1, "quote": "count = 3"}],
                    }
                ],
            }
        )

    def make_engine(disabled):
        router = ModelRouter(state, candidates=candidates)
        for pid in disabled:
            router.disable_provider(pid)
        engine = AutonomousMissionEngine(store, router)
        monkeypatch.setattr(engine, "_invoke_candidate", implement)
        monkeypatch.setattr(engine, "_run_tests", tests)
        return engine

    monkeypatch.setattr(mission_engine, "_ollama_direct_complete", review)
    first = make_engine({"reviewer-b"}).run_mission(mid)
    assert first.final_status == "WAITING_FOR_PROVIDER"
    original = store.list_evidence(mid)
    assert store.list_criteria(mid)[0]["status"] == "PASS"
    assert not store.verify_completion(mid)[0]
    original_tests = list(test_calls)

    second = make_engine(set()).run_mission(mid)
    assert second.final_status == "COMPLETE"
    assert not second.commits_created
    assert test_calls == original_tests
    assert calls == ["ollama/reviewer-a", "ollama/reviewer-a", "ollama/reviewer-b"]
    final = store.list_evidence(mid)
    assert final[: len(original)] == original
    assert [ev for ev in final if ev.kind == "review_verdict_1"] == [
        ev for ev in original if ev.kind == "review_verdict_1"
    ]
    assert store.verify_completion(mid)[0]


def test_recovery_does_not_repeat_unreconciled_task_commit(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    sup = MissionSupervisor(tmp_path / "state")
    s = sup.store
    m = s.create_mission(objective="preserve commit", repository=str(repo))
    s.transition(m.mission_id, MissionStatus.READY, reason="ready")
    s.transition(m.mission_id, MissionStatus.RUNNING, reason="running")
    s.upsert_task(
        m.mission_id,
        task_id="t01",
        title="task",
        status=MissionTaskStatus.IN_PROGRESS,
        allowed_paths=["app.py"],
    )
    (repo / "app.py").write_text("def add(a,b): return a+b\n")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", f"agf({m.mission_id}): t01 - task"],
        check=True,
        capture_output=True,
    )
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    result = sup.recover_abandoned_missions(auto_resume=False)
    assert result[0]["action"] == "halted_unreconciled_commit"
    assert s.get_mission(m.mission_id).status == MissionStatus.HUMAN_REQUIRED
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]) == head
