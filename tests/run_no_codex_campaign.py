"""Isolated 12-task No-Codex validation campaign (Ollama + OpenCode + OmniRoute, 0 EUR)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

ORCH_ROOT = (
    Path(os.environ.get("AGF_PROJECTS_ROOT", Path(__file__).resolve().parents[2]))
    / "AGF-Orchestrator"
)
DESKTOP_SRC = (
    Path(os.environ.get("AGF_PROJECTS_ROOT", Path(__file__).resolve().parents[2]))
    / "AGF-Desktop/src"
)
for p in (str(ORCH_ROOT / "src"), str(DESKTOP_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from agf_desktop.v2_bridge import V2BackendBridge  # noqa: E402

from agf_orchestrator.mission_engine import AutonomousMissionEngine  # noqa: E402
from agf_orchestrator.mission_store import MissionStore  # noqa: E402
from agf_orchestrator.model_router import ModelRouter  # noqa: E402

CAMPAIGN_DIR = (
    Path(os.environ.get("AGF_PROJECTS_ROOT", Path(__file__).resolve().parents[2]))
    / "_validation-sandbox/cert-campaigns/campaign-d-no-codex"
)


def _init_repo(repo: Path) -> None:
    if repo.exists():
        shutil.rmtree(repo)
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "nocodex@agf.local"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF NoCodex"], check=True)
    (repo / ".gitignore").write_text(
        "__pycache__/\n.pytest_cache/\n*.pyc\n*.db\n*.sqlite*\n.agf-worktrees/\n", encoding="utf-8"
    )
    (repo / ".keep").write_text("", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "initial seed"], check=True, capture_output=True
    )


def run_no_codex_campaign() -> dict:
    repo = CAMPAIGN_DIR / "repo"
    state_dir = CAMPAIGN_DIR / "agf-state"
    if state_dir.exists():
        shutil.rmtree(state_dir)
    _init_repo(repo)

    tasks_spec = [
        (
            "t01",
            "Package setup",
            "Create pyproject.toml (name='qflow') and empty src/qflow/__init__.py.",
            [],
            ["pyproject.toml", "src/qflow/__init__.py"],
        ),
        (
            "t02",
            "Config module",
            (
                "Create src/qflow/config.py with QFlowConfig dataclass (db_path=':memory:', "
                'max_retries=3, default_priority=5) and from_env().'
            ),
            ["t01"],
            ["src/qflow/config.py"],
        ),
        (
            "t03",
            "Job models",
            (
                'Create src/qflow/models.py with Job dataclass (job_id, queue, payload, '
                'priority, status, attempts, error) and to_dict().'
            ),
            ["t01"],
            ["src/qflow/models.py"],
        ),
        (
            "t04",
            "SQLite job store",
            (
                'Create src/qflow/storage.py with JobStore(db_path) keeping a persistent '
                'self._conn (check_same_thread=False), init_schema(), save_job(), get_job(), '
                'list_jobs().'
            ),
            ["t02", "t03"],
            ["src/qflow/storage.py"],
        ),
        (
            "t05",
            "Retry policy",
            (
                'Create src/qflow/retry_policy.py with compute_backoff(attempt, base=1.0, '
                'cap=30.0) and should_retry(attempt, max_retries).'
            ),
            ["t02"],
            ["src/qflow/retry_policy.py"],
        ),
        (
            "t06",
            "Queue service",
            (
                'Create src/qflow/queue_service.py with QueueService(store, retry_policy): '
                'enqueue(queue, payload, priority=5), dequeue(queue), ack(job_id), '
                'nack(job_id, error).'
            ),
            ["t04", "t05"],
            ["src/qflow/queue_service.py"],
        ),
        (
            "t07",
            "Metrics service",
            (
                'Create src/qflow/metrics.py with QueueMetrics(store): counts_by_status(), '
                'average_attempts(), summary().'
            ),
            ["t04"],
            ["src/qflow/metrics.py"],
        ),
        (
            "t08",
            "Exporter",
            "Create src/qflow/exporter.py with export_jobs_json(jobs) and export_jobs_csv(jobs).",
            ["t03"],
            ["src/qflow/exporter.py"],
        ),
        (
            "t09",
            "REST API",
            (
                'Create src/qflow/api.py with QFlowAPI(queue_service, metrics, exporter) '
                'exposing handle(method, path, body=None) -> tuple[int, dict|str] for GET '
                '/health, POST /jobs, POST /jobs/dequeue, POST /jobs/<id>/ack, GET /metrics, '
                'GET /export/csv.'
            ),
            ["t06", "t07", "t08"],
            ["src/qflow/api.py"],
        ),
        (
            "t10",
            "Core queue unit tests",
            (
                'Create tests/test_queue_core.py with pytest tests for QFlowConfig, '
                'JobStore, compute_backoff, and QueueService (enqueue/dequeue priority, ack, '
                'nack retry vs dead-letter).'
            ),
            ["t06"],
            ["tests/test_queue_core.py"],
        ),
        (
            "t11",
            "API & metrics unit tests",
            (
                'Create tests/test_api_metrics.py with pytest tests for QueueMetrics, '
                'export_jobs_csv/json, and QFlowAPI endpoints.'
            ),
            ["t09"],
            ["tests/test_api_metrics.py"],
        ),
        (
            "t12",
            "Documentation",
            "Create README.md summarizing QFlow modules, API routes, and pytest usage.",
            ["t10", "t11"],
            ["README.md"],
        ),
    ]

    bridge = V2BackendBridge(state_dir)
    bridge.create_project(
        {"name": "campaign-d-no-codex", "repository": str(repo), "branch": "main"}
    )
    m_resp = bridge.create_mission(
        {
            "objective": (
                'Build QFlow Python job queue & REST API without Codex (free/local models '
                'only)'
            ),
            "repository": str(repo),
            "branch": "main",
            "allowed_paths": sorted({p for t in tasks_spec for p in t[4]}),
            "tasks": [
                {
                    "task_id": tid,
                    "title": title,
                    "description": desc,
                    "depends_on": dep,
                    "allowed_paths": ap,
                }
                for tid, title, desc, dep, ap in tasks_spec
            ],
            "metadata": {
                "campaign": "D-no-codex",
                "private_repo": False,
                "disabled_providers": ["codex-cli"],
            },
        }
    )
    mission_id = m_resp["mission"]["mission_id"]

    t0 = time.monotonic()
    store = MissionStore(state_dir)
    router = ModelRouter(state_dir, disabled_providers={"codex-cli"})
    engine = AutonomousMissionEngine(store, router, max_task_attempts=5, max_workers=2)
    report = engine.run_mission(mission_id)
    elapsed_s = round(time.monotonic() - t0, 2)

    final_tasks = store.list_tasks(mission_id)
    provider_counts: dict[str, int] = {}
    for t in final_tasks:
        key_p = f"{t.assigned_agent}:{t.assigned_model}" if t.assigned_agent else "unassigned"
        provider_counts[key_p] = provider_counts.get(key_p, 0) + 1

    codex_tasks = sum(
        1
        for t in final_tasks
        if (t.assigned_agent == "codex") or ("gpt-5.6-sol" in (t.assigned_model or ""))
    )
    result = {
        "campaign": "D-no-codex",
        "mission_id": mission_id,
        "repo": str(repo),
        "elapsed_s": elapsed_s,
        "codex_tasks_executed": codex_tasks,
        "report": asdict(report),
        "provider_counts": provider_counts,
        "router_efficiency": router.efficiency_report(),
        "external_interventions": 0,
        "success": (
            report.final_status == "COMPLETE"
            and report.tasks_completed == len(tasks_spec)
            and codex_tasks == 0
            and report.additional_cost_eur == 0.0
        ),
    }
    out_file = ORCH_ROOT / "docs" / "campaign_D_no_codex_metrics.json"
    out_file.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    res = run_no_codex_campaign()
    print(
        json.dumps(
            {
                "campaign": res["campaign"],
                "final_status": res["report"]["final_status"],
                "tasks_completed": res["report"]["tasks_completed"],
                "tasks_total": res["report"]["tasks_total"],
                "codex_tasks_executed": res["codex_tasks_executed"],
                "elapsed_s": res["elapsed_s"],
                "provider_counts": res["provider_counts"],
                "quota_alerts": res["router_efficiency"].get("quota_alerts", []),
                "success": res["success"],
            },
            indent=2,
        )
    )
    raise SystemExit(0 if res["success"] else 1)
