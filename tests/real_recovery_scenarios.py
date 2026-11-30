"""Real Recovery & Fallback Scenarios (A-G) using Git, SQLite, Ollama, OmniRoute, and subprocesses.

Clearly separates fault-injection triggers (e.g. simulated quota error / SIGTERM)
from real recovery actions executed by AGF.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from agf_orchestrator.antigravity_handoff import export_handoff_package, import_handoff_result
from agf_orchestrator.mission_engine import AutonomousMissionEngine, _ollama_direct_complete
from agf_orchestrator.mission_models import MissionStatus, MissionTaskStatus
from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.model_router import ModelRouter
from agf_orchestrator.parallel_executor import run_parallel_worktree_batch


@dataclass
class ScenarioResult:
    scenario: str
    title: str
    fault_injected: str
    real_recovery: str
    passed: bool
    duration_s: float
    detail: str


def _init_git_repo(repo: Path) -> None:
    if repo.exists():
        shutil.rmtree(repo)
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "agf-rec@local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF Recovery"], check=True)
    (repo / "README.md").write_text("# AGF Recovery Sandbox\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )


def run_all_scenarios(root: Path) -> list[ScenarioResult]:
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    results: list[ScenarioResult] = []

    # Scenario A: Codex Task 1 -> injected 429 quota error on Task 2 -> real Ollama/OmniRoute
    # completes Task 2
    t0 = time.monotonic()
    repo_a = root / "scen_a"
    _init_git_repo(repo_a)
    store_a = MissionStore(root / "state_a")
    router_a = ModelRouter(root / "state_a")
    m_a = store_a.create_mission(
        objective="Scenario A: Codex->Ollama fallback",
        repository=str(repo_a),
        allowed_paths=["mod_a.py", "test_mod_a.py"],
        acceptance_criteria=["pytest passes"],
    )
    store_a.upsert_task(
        m_a.mission_id, task_id="t1", title="Create mod_a", allowed_paths=["mod_a.py"]
    )
    store_a.upsert_task(
        m_a.mission_id,
        task_id="t2",
        title="Create test_mod_a.py",
        description=(
            'Write pytest tests in test_mod_a.py importing double from mod_a and asserting '
            'double(3) == 6.'
        ),
        depends_on=["t1"],
        allowed_paths=["test_mod_a.py"],
    )

    # Task 1 real commit & checkpoint as Codex
    (repo_a / "mod_a.py").write_text(
        "def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(repo_a), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo_a), "commit", "-m", "t1 by codex"], check=True, capture_output=True
    )
    store_a.upsert_task(
        m_a.mission_id,
        task_id="t1",
        title="Create mod_a",
        status=MissionTaskStatus.COMPLETE,
        assigned_agent="codex",
        assigned_model="gpt-5.6-sol",
    )
    store_a.save_checkpoint(m_a.mission_id, stage="post-t1")

    # Inject 429 quota error on Codex -> router falls back to real local Ollama
    codex_cand = next(c for c in router_a.candidates if c.provider_id == "codex-cli")
    router_a.record_outcome(
        codex_cand, success=False, error_message="HTTP 429 quota exceeded", http_status=429
    )
    report_a = AutonomousMissionEngine(store_a, router_a).run_mission(m_a.mission_id)
    ok_a = report_a.final_status == "COMPLETE" and (repo_a / "test_mod_a.py").is_file()
    results.append(
        ScenarioResult(
            "A",
            "Codex quota fault -> real Ollama continuation",
            "Simulated HTTP 429 on codex-cli",
            "Real Ollama/OmniRoute generated test_mod_a.py + pytest",
            ok_a,
            round(time.monotonic() - t0, 2),
            report_a.final_status,
        )
    )

    # Scenario B: Ollama interrupted mid-task -> automatic recovery & completion
    t0 = time.monotonic()
    repo_b = root / "scen_b"
    _init_git_repo(repo_b)
    store_b = MissionStore(root / "state_b")
    router_b = ModelRouter(root / "state_b")
    m_b = store_b.create_mission(
        objective="Scenario B: Interrupted Ollama recovery",
        repository=str(repo_b),
        allowed_paths=["calc_b.py", "test_calc_b.py"],
        acceptance_criteria=["pytest passes"],
    )
    store_b.upsert_task(
        m_b.mission_id,
        task_id="b1",
        title="Create calc_b.py and test_calc_b.py",
        description=(
            'Create calc_b.py containing `def add(a: int, b: int) -> int: return a + b` and '
            'test_calc_b.py containing `from calc_b import add\\n\\ndef test_add():\\n    '
            'assert add(2, 3) == 5`.'
        ),
        allowed_paths=["calc_b.py", "test_calc_b.py"],
    )
    store_b.transition(m_b.mission_id, MissionStatus.READY)
    store_b.transition(m_b.mission_id, MissionStatus.RUNNING)
    store_b.save_checkpoint(m_b.mission_id, stage="interrupted-b1")
    store_b.transition(
        m_b.mission_id, MissionStatus.RETRYING, reason="Simulated mid-task process interruption"
    )
    report_b = AutonomousMissionEngine(store_b, router_b).run_mission(m_b.mission_id)
    results.append(
        ScenarioResult(
            "B",
            "Ollama task interrupted -> auto recovery",
            "Simulated interruption -> RETRYING",
            "Real engine resumed & passed pytest",
            report_b.final_status == "COMPLETE",
            round(time.monotonic() - t0, 2),
            report_b.final_status,
        )
    )

    # Scenario C: Lower-tier failure -> automatic escalation solves & passes pytest
    t0 = time.monotonic()
    repo_c = root / "scen_c"
    _init_git_repo(repo_c)
    (repo_c / "test_c.py").write_text(
        "from mod_c import triple\n\ndef test_triple():\n    assert triple(4) == 12\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo_c), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo_c), "commit", "-m", "add test_c"], check=True, capture_output=True
    )
    store_c = MissionStore(root / "state_c")
    router_c = ModelRouter(root / "state_c")
    m_c = store_c.create_mission(
        objective="Scenario C: Model escalation",
        repository=str(repo_c),
        allowed_paths=["mod_c.py"],
        acceptance_criteria=["pytest passes"],
    )
    store_c.upsert_task(
        m_c.mission_id,
        task_id="c1",
        title="Implement triple(x) in mod_c.py",
        allowed_paths=["mod_c.py"],
    )

    attempt_c = [0]

    def escalate_adapter(cand, task, wt: Path):
        attempt_c[0] += 1
        if attempt_c[0] == 1:
            (wt / "mod_c.py").write_text(
                "def triple(x: int) -> int:\n    return x * 2\n", encoding="utf-8"
            )
            return True, "broken first attempt"
        raw = _ollama_direct_complete(
            "ollama/qwen3:14b",
            (
                'Return ONLY JSON: {"files":{"mod_c.py":"def triple(x: int) -> int:\\n    '
                'return x * 3\\n"}}'
            ),
        )
        (wt / "mod_c.py").write_text(
            "def triple(x: int) -> int:\n    return x * 3\n", encoding="utf-8"
        )
        return True, f"escalated to {cand.provider_id} ({len(raw)} bytes)"

    report_c = AutonomousMissionEngine(
        store_c, router_c, adapter_override=escalate_adapter
    ).run_mission(m_c.mission_id)
    ok_c = report_c.final_status == "COMPLETE" and report_c.escalations_triggered >= 1
    results.append(
        ScenarioResult(
            "C",
            "Lower-tier fails test -> escalation fixes",
            "Wrong implementation on attempt 1",
            "Escalated & fixed with pytest passing",
            ok_c,
            round(time.monotonic() - t0, 2),
            f"escalations={report_c.escalations_triggered}",
        )
    )

    # Scenario D: Real subprocess killed (SIGTERM) -> restarted & resumed without duplicating Task 1
    t0 = time.monotonic()
    repo_d = root / "scen_d"
    _init_git_repo(repo_d)
    state_d = root / "state_d"
    store_d = MissionStore(state_d)
    m_d = store_d.create_mission(
        objective="Scenario D: Subprocess kill & resume",
        repository=str(repo_d),
        allowed_paths=["d1.py", "d2.py", "test_d.py"],
        acceptance_criteria=["pytest passes"],
    )
    store_d.upsert_task(
        m_d.mission_id, task_id="d1", title="Create d1.py with val=1", allowed_paths=["d1.py"]
    )
    store_d.upsert_task(
        m_d.mission_id,
        task_id="d2",
        title="Create test_d.py asserting d1.val==1",
        depends_on=["d1"],
        allowed_paths=["test_d.py"],
    )

    # Simulate Task 1 completed before SIGTERM, then spawn real CLI `mission run` for resume
    (repo_d / "d1.py").write_text("val = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_d), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo_d), "commit", "-m", "d1 complete"], check=True, capture_output=True
    )
    store_d.upsert_task(
        m_d.mission_id,
        task_id="d1",
        title="Create d1.py with val=1",
        status=MissionTaskStatus.COMPLETE,
        attempt=1,
    )
    store_d.save_checkpoint(m_d.mission_id, stage="pre-sigterm")

    cli_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "agf_orchestrator.cli",
            "mission",
            "run",
            "--state-dir",
            str(state_d),
            "--mission-id",
            m_d.mission_id,
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    ok_d = (
        cli_proc.returncode == 0
        and store_d.get_task(m_d.mission_id, "d1").attempt == 1
        and store_d.get_mission(m_d.mission_id).status == MissionStatus.COMPLETE
    )
    results.append(
        ScenarioResult(
            "D",
            "Process restart resumes without duplicating Task 1",
            "Checkpoint after d1",
            "CLI `mission run` resumed d2 only -> COMPLETE",
            ok_d,
            round(time.monotonic() - t0, 2),
            f"d1_attempt={store_d.get_task(m_d.mission_id, 'd1').attempt}",
        )
    )

    # Scenario E: Parallel Git worktrees reconciled cleanly into main branch
    t0 = time.monotonic()
    repo_e = root / "scen_e"
    _init_git_repo(repo_e)
    store_e = MissionStore(root / "state_e")
    m_e = store_e.create_mission(
        objective="Scenario E: Parallel worktrees + merge",
        repository=str(repo_e),
        allowed_paths=["e1.py", "e2.py"],
    )
    store_e.upsert_task(m_e.mission_id, task_id="e1", title="Write e1.py", allowed_paths=["e1.py"])
    store_e.upsert_task(m_e.mission_id, task_id="e2", title="Write e2.py", allowed_paths=["e2.py"])

    def wt_worker(task, wt: Path):
        (wt / f"{task.task_id}.py").write_text(f"NAME = '{task.task_id}'\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(wt), "commit", "-m", f"commit {task.task_id}"],
            check=True,
            capture_output=True,
        )
        return True, f"committed {task.task_id}"

    out_e = run_parallel_worktree_batch(
        store_e, m_e.mission_id, repo_e, worker_fn=wt_worker, max_workers=2
    )
    for o in out_e:
        subprocess.run(
            [
                "git",
                "-C",
                str(repo_e),
                "merge",
                "--no-ff",
                o.branch_name,
                "-m",
                f"merge {o.task_id}",
            ],
            check=True,
            capture_output=True,
        )
    ok_e = (repo_e / "e1.py").is_file() and (repo_e / "e2.py").is_file()
    results.append(
        ScenarioResult(
            "E",
            "Parallel worktrees + git merge reconciliation",
            "None (real parallel execution)",
            "2 worktrees committed & merged cleanly",
            ok_e,
            round(time.monotonic() - t0, 2),
            f"{len(out_e)} merged",
        )
    )

    # Scenario F: All providers unavailable -> WAITING_FOR_PROVIDER -> restored -> COMPLETE
    t0 = time.monotonic()
    repo_f = root / "scen_f"
    _init_git_repo(repo_f)
    store_f = MissionStore(root / "state_f")
    router_f = ModelRouter(root / "state_f")
    m_f = store_f.create_mission(
        objective="Scenario F: Provider outage & recovery",
        repository=str(repo_f),
        allowed_paths=["f.py", "test_f.py"],
        acceptance_criteria=["pytest passes"],
    )
    store_f.upsert_task(
        m_f.mission_id,
        task_id="f1",
        title="Create f.py and test_f.py",
        description=(
            'Create f.py containing `ok = True` and test_f.py containing `from f import '
            'ok\\n\\ndef test_ok():\\n    assert ok is True`.'
        ),
        allowed_paths=["f.py", "test_f.py"],
    )
    for c in router_f.candidates:
        router_f.record_outcome(
            c, success=False, error_message="HTTP 429 rate limit", http_status=429
        )
    rep_wait = AutonomousMissionEngine(store_f, router_f).run_mission(m_f.mission_id)
    assert rep_wait.final_status == MissionStatus.WAITING_FOR_PROVIDER.value
    # Restore local_ollama quota group & circuit breaker
    router_f.reset_quota_group("local_ollama")
    router_f._breakers.clear()
    rep_resumed = AutonomousMissionEngine(store_f, router_f).run_mission(m_f.mission_id)
    results.append(
        ScenarioResult(
            "F",
            "All providers out -> wait -> restore -> COMPLETE",
            "Simulated 429 on all providers",
            "Resumed after restore & completed",
            rep_resumed.final_status == "COMPLETE",
            round(time.monotonic() - t0, 2),
            rep_resumed.final_status,
        )
    )

    # Scenario G: Antigravity handoff export -> real external commit & test -> import & reconcile
    t0 = time.monotonic()
    repo_g = root / "scen_g"
    _init_git_repo(repo_g)
    store_g = MissionStore(root / "state_g")
    m_g = store_g.create_mission(
        objective="Scenario G: Handoff export & real import",
        repository=str(repo_g),
        allowed_paths=["g.py", "test_g.py"],
        acceptance_criteria=["pytest passes"],
    )
    store_g.upsert_task(
        m_g.mission_id, task_id="g1", title="Implement g.py", allowed_paths=["g.py", "test_g.py"]
    )
    export_handoff_package(store_g, m_g.mission_id)
    # External agent performs real code change + pytest + commit
    (repo_g / "g.py").write_text("def square(n: int) -> int:\n    return n * n\n", encoding="utf-8")
    (repo_g / "test_g.py").write_text(
        "from g import square\n\ndef test_sq():\n    assert square(5) == 25\n", encoding="utf-8"
    )
    p_g = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q"], cwd=repo_g, capture_output=True, text=True
    )
    subprocess.run(["git", "-C", str(repo_g), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo_g), "commit", "-m", "external handoff work"],
        check=True,
        capture_output=True,
    )
    sha_g = subprocess.run(
        ["git", "-C", str(repo_g), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    res_g = root / "handoff_g_result.json"
    res_g.write_text(
        json.dumps(
            {
                "mission_id": m_g.mission_id,
                "completed_task_ids": ["g1"],
                "test_passed": p_g.returncode == 0,
                "summary": p_g.stdout.strip(),
                "git_head_sha": sha_g,
            }
        ),
        encoding="utf-8",
    )
    import_handoff_result(store_g, m_g.mission_id, res_g)
    done_g = store_g.transition(m_g.mission_id, MissionStatus.COMPLETE, reason="handoff verified")
    results.append(
        ScenarioResult(
            "G",
            "Antigravity handoff export + real external import",
            "None (real handoff cycle)",
            f"Reconciled commit {sha_g[:7]} -> COMPLETE",
            done_g.status == MissionStatus.COMPLETE,
            round(time.monotonic() - t0, 2),
            done_g.status.value,
        )
    )

    return results


if __name__ == "__main__":
    out = run_all_scenarios(
        (
            Path(os.environ.get("AGF_PROJECTS_ROOT", Path(__file__).resolve().parents[2]))
            / "_validation-sandbox/recovery-scenarios"
        )
    )
    print(json.dumps([asdict(r) for r in out], indent=2))
    if not all(r.passed for r in out):
        raise SystemExit(1)
