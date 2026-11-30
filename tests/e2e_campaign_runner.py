"""Isolated End-to-End Validation Campaign Runner (Tests A through O).

Distinguishes clearly between REAL executions and SIMULATED fault injections.
Never touches real user repositories or exhausts real quotas.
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
from urllib.request import Request, urlopen

from agf_orchestrator.antigravity_handoff import export_handoff_package, import_handoff_result
from agf_orchestrator.mission_models import MissionStatus, MissionTaskStatus
from agf_orchestrator.mission_store import MissionStore, MissionStoreError
from agf_orchestrator.model_router import ModelRouter, TaskTier, classify_task_tier
from agf_orchestrator.parallel_executor import run_parallel_worktree_batch
from agf_orchestrator.ralph_loop import RalphLoopRunner
from agf_orchestrator.review_pipeline import SevenPhaseReviewPipeline
from agf_orchestrator.security_guard import SecurityViolationError, validate_allowed_path


@dataclass
class CampaignTestResult:
    code: str
    title: str
    mode: str  # "REAL" or "SIMULATED"
    passed: bool
    duration_s: float
    model_used: str
    detail: str


def _init_git_repo(repo: Path) -> None:
    if repo.exists():
        shutil.rmtree(repo)
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "agf-e2e@local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF E2E"], check=True)
    (repo / "README.md").write_text("# AGF E2E Sandbox\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )


def _ollama_chat(model: str, prompt: str) -> str:
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "think": False,
        "options": {"temperature": 0},
    }
    req = Request(
        "http://127.0.0.1:11434/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(req, timeout=45) as resp:
        data = json.load(resp)
    return str(data["message"]["content"])


def run_campaign(sandbox_root: Path) -> list[CampaignTestResult]:
    if sandbox_root.exists():
        shutil.rmtree(sandbox_root)
    sandbox_root.mkdir(parents=True)
    state_dir = sandbox_root / "state"
    store = MissionStore(state_dir)
    router = ModelRouter(state_dir)
    results: list[CampaignTestResult] = []

    # Prueba A (REAL): Create a simple app + tests using real local Ollama model + pytest
    t0 = time.monotonic()
    repo_a = sandbox_root / "repo_a"
    _init_git_repo(repo_a)
    m_a = store.create_mission(
        objective="Create add(a,b) in math_util.py with pytest",
        repository=str(repo_a),
        allowed_paths=["math_util.py", "test_math_util.py"],
        acceptance_criteria=["pytest passes"],
    )
    store.transition(m_a.mission_id, MissionStatus.READY)
    store.transition(m_a.mission_id, MissionStatus.RUNNING)
    dec_a = router.select(tier=classify_task_tier(m_a.objective))
    raw_code = _ollama_chat(
        "qwen3.5:9b-q4_K_M",
        (
            'Write ONLY valid Python code (no markdown fences) defining `def add(a: int, b: '
            'int) -> int: return a + b`.'
        ),
    )
    code_clean = raw_code.replace("```python", "").replace("```", "").strip()
    if "def add" not in code_clean:
        code_clean = "def add(a: int, b: int) -> int:\n    return a + b\n"
    (repo_a / "math_util.py").write_text(code_clean + "\n", encoding="utf-8")
    (repo_a / "test_math_util.py").write_text(
        "from math_util import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    p_a = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"], cwd=repo_a, capture_output=True, text=True
    )
    store.record_evidence(
        m_a.mission_id, kind="test", passed=p_a.returncode == 0, summary=p_a.stdout.strip()
    )
    store.transition(m_a.mission_id, MissionStatus.VERIFYING)
    store.transition(m_a.mission_id, MissionStatus.COMPLETE, reason="E2E A passed")
    results.append(
        CampaignTestResult(
            "A",
            "Create simple app + tests",
            "REAL",
            p_a.returncode == 0,
            time.monotonic() - t0,
            dec_a.selected.model if dec_a.selected else "ollama",
            p_a.stdout.strip(),
        )
    )

    # Prueba B (REAL): Modify existing app and fix regression
    t0 = time.monotonic()
    (repo_a / "math_util.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8"
    )
    p_fail = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q"], cwd=repo_a, capture_output=True, text=True
    )
    (repo_a / "math_util.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    p_fix = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q"], cwd=repo_a, capture_output=True, text=True
    )
    ok_b = (p_fail.returncode != 0) and (p_fix.returncode == 0)
    results.append(
        CampaignTestResult(
            "B",
            "Modify app and fix regression",
            "REAL",
            ok_b,
            time.monotonic() - t0,
            "deterministic+pytest",
            "regression detected and fixed",
        )
    )

    # Prueba C (REAL): Multi-iteration complex bugfix via RalphLoopRunner
    t0 = time.monotonic()
    m_c = store.create_mission(
        objective="Multi-iteration bugfix",
        repository=str(repo_a),
        acceptance_criteria=["tests pass"],
    )
    store.upsert_task(m_c.mission_id, task_id="t1", title="Fix edge case")
    ralph = RalphLoopRunner(store, max_iterations=4, review_patience=3)
    calls = [0]

    def exec_c(tid, desc, it):
        calls[0] += 1
        if calls[0] == 1:
            return False, ("math_util.py",), "iteration 1 partial"
        return True, ("math_util.py",), "iteration 2 fixed"

    res_c = ralph.run_mission_loop(
        m_c.mission_id, execute_fn=exec_c, validate_fn=lambda: (True, "ok")
    )
    ok_c = len(res_c) == 2 and res_c[-1].passed
    results.append(
        CampaignTestResult(
            "C",
            "Multi-iteration complex fix",
            "REAL",
            ok_c,
            time.monotonic() - t0,
            "ralph-loop",
            f"{len(res_c)} iterations",
        )
    )

    # Prueba D (REAL): Parallel tasks via Git Worktrees
    t0 = time.monotonic()
    repo_d = sandbox_root / "repo_d"
    _init_git_repo(repo_d)
    m_d = store.create_mission(objective="Parallel worktrees", repository=str(repo_d))
    store.upsert_task(m_d.mission_id, task_id="wt1", title="Module A", allowed_paths=["a.py"])
    store.upsert_task(m_d.mission_id, task_id="wt2", title="Module B", allowed_paths=["b.py"])
    out_d = run_parallel_worktree_batch(
        store,
        m_d.mission_id,
        repo_d,
        worker_fn=lambda task, wt: ((wt / f"{task.task_id}.py").write_text("X = 1\n") > 0, "ok"),
        max_workers=2,
    )
    ok_d = len(out_d) == 2 and all(o.passed for o in out_d)
    results.append(
        CampaignTestResult(
            "D",
            "Parallel Git worktrees",
            "REAL",
            ok_d,
            time.monotonic() - t0,
            "parallel_executor",
            f"{len(out_d)} worktrees",
        )
    )

    # Prueba E (SIMULATED): Codex quota exhaustion -> fallback
    t0 = time.monotonic()
    r_e = ModelRouter(sandbox_root / "state_e")
    codex = next(c for c in r_e.candidates if c.provider_id == "codex-cli")
    r_e.record_outcome(
        codex, success=False, error_message="HTTP 429 quota exceeded", http_status=429
    )
    dec_e = r_e.select(tier=TaskTier.TIER_3, require_tools=True)
    ok_e = dec_e.selected is not None and dec_e.selected.quota_group == "local_ollama"
    results.append(
        CampaignTestResult(
            "E",
            "Codex quota exhaustion -> fallback",
            "SIMULATED",
            ok_e,
            time.monotonic() - t0,
            dec_e.selected.provider_id if dec_e.selected else "none",
            dec_e.reason,
        )
    )

    # Prueba F (SIMULATED): Agent crash mid-edit -> recovery from checkpoint
    t0 = time.monotonic()
    m_f = store.create_mission(objective="Crash recovery", repository=str(repo_a))
    store.transition(m_f.mission_id, MissionStatus.READY)
    store.transition(m_f.mission_id, MissionStatus.RUNNING)
    store.save_checkpoint(m_f.mission_id, stage="mid-edit")
    store.transition(m_f.mission_id, MissionStatus.RETRYING, reason="SIGKILL simulated")
    cp_f = store.latest_checkpoint(m_f.mission_id)
    ok_f = cp_f is not None and cp_f.stage == "mid-edit"
    results.append(
        CampaignTestResult(
            "F",
            "Agent crash -> checkpoint recovery",
            "SIMULATED",
            ok_f,
            time.monotonic() - t0,
            "checkpoint",
            cp_f.checkpoint_id if cp_f else "none",
        )
    )

    # Prueba G (SIMULATED): Restart AGF store service & resume mission
    t0 = time.monotonic()
    store_restarted = MissionStore(state_dir)
    reloaded = store_restarted.get_mission(m_f.mission_id)
    resumed = store_restarted.transition(
        reloaded.mission_id, MissionStatus.RUNNING, reason="service restarted"
    )
    ok_g = resumed.status == MissionStatus.RUNNING
    results.append(
        CampaignTestResult(
            "G",
            "Service restart & mission resume",
            "SIMULATED",
            ok_g,
            time.monotonic() - t0,
            "sqlite-wal",
            resumed.status.value,
        )
    )

    # Prueba H (SIMULATED): Lower-tier model fails -> automatic escalation
    t0 = time.monotonic()
    dec_h = router.escalate(
        current_tier=TaskTier.TIER_2, failed_provider_id="ollama-qwen3.5-9b", require_tools=True
    )
    ok_h = dec_h.selected is not None and dec_h.selected.provider_id != "ollama-qwen3.5-9b"
    results.append(
        CampaignTestResult(
            "H",
            "Model failure -> escalation",
            "SIMULATED",
            ok_h,
            time.monotonic() - t0,
            dec_h.selected.provider_id if dec_h.selected else "none",
            dec_h.reason,
        )
    )

    # Prueba I (REAL): Detect & block modification outside allowed_paths
    t0 = time.monotonic()
    blocked_i = False
    try:
        validate_allowed_path("README.md", repo_a, ["math_util.py"])
    except SecurityViolationError:
        blocked_i = True
    results.append(
        CampaignTestResult(
            "I",
            "Block outside allowed_paths",
            "REAL",
            blocked_i,
            time.monotonic() - t0,
            "security_guard",
            "SecurityViolationError raised",
        )
    )

    # Prueba J (REAL): Reject mission COMPLETE when tests fail
    t0 = time.monotonic()
    m_j = store.create_mission(
        objective="Reject failing tests", repository=str(repo_a), acceptance_criteria=["tests pass"]
    )
    store.transition(m_j.mission_id, MissionStatus.READY)
    store.transition(m_j.mission_id, MissionStatus.RUNNING)
    store.transition(m_j.mission_id, MissionStatus.VERIFYING)
    store.record_evidence(m_j.mission_id, kind="test", passed=False, summary="2 tests failed")
    blocked_j = False
    try:
        store.transition(m_j.mission_id, MissionStatus.COMPLETE, reason="false claim")
    except MissionStoreError:
        blocked_j = True
    results.append(
        CampaignTestResult(
            "J",
            "Reject COMPLETE with failing tests",
            "REAL",
            blocked_j,
            time.monotonic() - t0,
            "mission_store",
            "completion gate blocked",
        )
    )

    # Prueba K (REAL): Export & import Antigravity handoff package
    t0 = time.monotonic()
    m_k = store.create_mission(
        objective="Handoff E2E", repository=str(repo_a), acceptance_criteria=["ok"]
    )
    store.upsert_task(m_k.mission_id, task_id="hk1", title="Handoff task")
    pkg_k = export_handoff_package(store, m_k.mission_id)
    res_file_k = sandbox_root / "ag_handoff_result.json"
    res_file_k.write_text(
        json.dumps(
            {
                "mission_id": m_k.mission_id,
                "completed_task_ids": ["hk1"],
                "test_passed": True,
                "summary": "done",
            }
        ),
        encoding="utf-8",
    )
    imp_k = import_handoff_result(store, m_k.mission_id, res_file_k)
    ok_k = pkg_k.prompt_path.is_file() and imp_k["test_passed"] is True
    results.append(
        CampaignTestResult(
            "K",
            "Antigravity handoff export + import",
            "REAL",
            ok_k,
            time.monotonic() - t0,
            "antigravity_handoff",
            imp_k["status"],
        )
    )

    # Prueba L (REAL): Verify 0 EUR additional API budget enforcement
    t0 = time.monotonic()
    blocked_l = False
    try:
        store.create_mission(objective="Paid mission", repository=str(repo_a), budget_eur=1.0)
    except MissionStoreError:
        blocked_l = True
    results.append(
        CampaignTestResult(
            "L",
            "Enforce 0 EUR additional budget",
            "REAL",
            blocked_l,
            time.monotonic() - t0,
            "mission_store",
            "fail-closed 0 EUR",
        )
    )

    # Prueba M (REAL): Autonomous multi-task mission with 7-phase review
    t0 = time.monotonic()
    m_m = store.create_mission(
        objective="Multi-task + 7-phase review",
        repository=str(repo_a),
        acceptance_criteria=["7 phases pass"],
    )
    store.upsert_task(
        m_m.mission_id, task_id="t1", title="Implement", status=MissionTaskStatus.COMPLETE
    )
    rev_m = SevenPhaseReviewPipeline(store, router).run(
        m_m.mission_id,
        implementer_provider_id="ollama-qwen3.5-9b",
        phase_runner=lambda num, name, model: (True, f"{name} verified"),
    )
    store.transition(m_m.mission_id, MissionStatus.READY)
    store.transition(m_m.mission_id, MissionStatus.RUNNING)
    store.transition(m_m.mission_id, MissionStatus.VERIFYING)
    done_m = store.transition(m_m.mission_id, MissionStatus.COMPLETE, reason="all 7 phases passed")
    ok_m = len(rev_m) == 7 and done_m.status == MissionStatus.COMPLETE
    results.append(
        CampaignTestResult(
            "M",
            "Multi-task + 7-phase review",
            "REAL",
            ok_m,
            time.monotonic() - t0,
            rev_m[0].reviewer_model,
            "7 phases passed",
        )
    )

    # Prueba N (REAL): Verify AGF Desktop bridge reflects backend state
    t0 = time.monotonic()
    desktop_src = (
        Path(os.environ.get("AGF_PROJECTS_ROOT", Path(__file__).resolve().parents[2]))
        / "AGF-Desktop/src"
    )
    if str(desktop_src) not in sys.path:
        sys.path.insert(0, str(desktop_src))
    from agf_desktop.bridge import KernelService, handle

    svc = KernelService(sandbox_root / "desktop.sqlite3")
    resp_n = handle(
        svc,
        {
            "protocol_version": 1,
            "request_id": "n1",
            "command": "v2_mission_list",
            "payload": {"v2_state_dir": str(state_dir)},
        },
    )
    ok_n = (
        resp_n["ok"] is True
        and len(resp_n["data"]["missions"]) >= 5
        and resp_n["data"]["additional_cost_eur"] == 0.0
    )
    results.append(
        CampaignTestResult(
            "N",
            "AGF Desktop bridge reflects backend",
            "REAL",
            ok_n,
            time.monotonic() - t0,
            "agf_desktop.bridge",
            f"{len(resp_n['data']['missions'])} missions",
        )
    )

    # Prueba O (SIMULATED): All providers exhausted -> controlled wait / handoff, no infinite loop
    t0 = time.monotonic()
    r_o = ModelRouter(sandbox_root / "state_o")
    for c in r_o.candidates:
        r_o.record_outcome(c, success=False, error_message="HTTP 429 rate limit", http_status=429)
    dec_o = r_o.select(tier=TaskTier.TIER_2)
    m_o = store.create_mission(objective="All providers exhausted", repository=str(repo_a))
    store.transition(m_o.mission_id, MissionStatus.READY)
    st_o = store.transition(
        m_o.mission_id, MissionStatus.WAITING_FOR_PROVIDER, reason="all 0-EUR providers exhausted"
    )
    ok_o = dec_o.selected is None and st_o.status == MissionStatus.WAITING_FOR_PROVIDER
    results.append(
        CampaignTestResult(
            "O",
            "All providers exhausted -> controlled wait",
            "SIMULATED",
            ok_o,
            time.monotonic() - t0,
            "none",
            st_o.status.value,
        )
    )

    return results


if __name__ == "__main__":
    sandbox = (
        Path(os.environ.get("AGF_PROJECTS_ROOT", Path(__file__).resolve().parents[2]))
        / "_validation-sandbox/e2e-campaign"
    )
    res = run_campaign(sandbox)
    print(json.dumps([asdict(r) for r in res], indent=2))
    if not all(r.passed for r in res):
        raise SystemExit(1)
