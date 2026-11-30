"""Step 6: Complex 25-Task Autonomous Programming Mission (TaskFlow Pro).

AGF autonomously designs, implements, tests, reviews, recovers from a controlled
mid-mission interruption, and verifies a full Python REST + SQLite + Web UI +
local-auth application in an isolated sandbox repository.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from agf_orchestrator.mission_engine import AutonomousMissionEngine
from agf_orchestrator.mission_models import MissionStatus
from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.model_router import ModelRouter


def _init_repo(repo: Path) -> None:
    if repo.exists():
        shutil.rmtree(repo)
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "agf-25@local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF Autonomous"], check=True)
    (repo / ".gitignore").write_text(
        "__pycache__/\n.pytest_cache/\n*.pyc\n*.sqlite3\n", encoding="utf-8"
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "taskflow-pro"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        '[tool.pytest.ini_options]\npythonpath = ["src"]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "taskflow").mkdir(parents=True)
    (repo / "src" / "taskflow" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests").mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "chore: bootstrap taskflow-pro"],
        check=True,
        capture_output=True,
    )


TASKS_SPEC: list[tuple[str, str, str, tuple[str, ...], tuple[str, ...]]] = [
    (
        "t01",
        "Config module",
        "Create src/taskflow/config.py with AppConfig dataclass (db_path, secret_salt, host, port)",
        (),
        ("src/taskflow/config.py",),
    ),
    (
        "t02",
        "Domain models",
        "Create src/taskflow/models.py with User, Task, Comment, AuditEntry dataclasses",
        (),
        ("src/taskflow/models.py",),
    ),
    (
        "t03",
        "SQLite schema & connection",
        (
            'Create src/taskflow/db.py with get_conn(db_path) and init_db(db_path) creating '
            'users, sessions, tasks, comments, audit_log tables'
        ),
        ("t01",),
        ("src/taskflow/db.py",),
    ),
    (
        "t04",
        "Password hashing & token auth",
        (
            'Create src/taskflow/auth.py with hash_password, verify_password, register_user, '
            'login_user, verify_token using hashlib.pbkdf2_hmac and secrets'
        ),
        ("t02", "t03"),
        ("src/taskflow/auth.py",),
    ),
    (
        "t05",
        "Task repository CRUD",
        (
            'Create src/taskflow/task_repo.py with create_task, get_task, list_tasks, '
            'update_task, delete_task'
        ),
        ("t02", "t03"),
        ("src/taskflow/task_repo.py",),
    ),
    (
        "t06",
        "Tag & filter helpers",
        (
            'Create src/taskflow/filters.py with filter_tasks(tasks, status=None, '
            'priority=None, tag=None, query=None)'
        ),
        ("t02",),
        ("src/taskflow/filters.py",),
    ),
    (
        "t07",
        "Comments repository",
        (
            'Create src/taskflow/comment_repo.py with add_comment(db_path, task_id, author, '
            'body) and list_comments(db_path, task_id)'
        ),
        ("t03", "t05"),
        ("src/taskflow/comment_repo.py",),
    ),
    (
        "t08",
        "Audit log repository",
        (
            'Create src/taskflow/audit_repo.py with log_action(db_path, actor, action, '
            'target_id) and list_audit(db_path, limit=50)'
        ),
        ("t03",),
        ("src/taskflow/audit_repo.py",),
    ),
    (
        "t09",
        "Task statistics service",
        (
            'Create src/taskflow/stats.py with compute_stats(db_path) returning counts by '
            'status and priority'
        ),
        ("t05",),
        ("src/taskflow/stats.py",),
    ),
    (
        "t10",
        "JSON export/import service",
        (
            'Create src/taskflow/io_service.py with export_tasks_json(db_path) and '
            'import_tasks_json(db_path, raw_json, owner_id)'
        ),
        ("t05",),
        ("src/taskflow/io_service.py",),
    ),
    (
        "t11",
        "Validation helpers",
        (
            'Create src/taskflow/validators.py with validate_task_payload(data) checking '
            'title, status, priority'
        ),
        (),
        ("src/taskflow/validators.py",),
    ),
    (
        "t12",
        "Web UI HTML template",
        (
            'Create src/taskflow/web_ui.py with render_dashboard_html() returning a clean '
            'HTML5+JS dashboard for TaskFlow Pro'
        ),
        (),
        ("src/taskflow/web_ui.py",),
    ),
    (
        "t13",
        "REST API handler",
        (
            'Create src/taskflow/api.py with make_handler(db_path) BaseHTTPRequestHandler '
            'supporting /health, /api/register, /api/login, /api/tasks, /api/stats, /'
        ),
        ("t04", "t05", "t06", "t09", "t11", "t12"),
        ("src/taskflow/api.py",),
    ),
    (
        "t14",
        "WSGI/HTTP server runner",
        (
            'Create src/taskflow/server.py with create_server(host, port, db_path) returning '
            'ThreadingHTTPServer'
        ),
        ("t13",),
        ("src/taskflow/server.py",),
    ),
    (
        "t15",
        "Unit tests: config & models",
        "Create tests/test_models.py testing AppConfig and dataclasses",
        ("t01", "t02"),
        ("tests/test_models.py",),
    ),
    (
        "t16",
        "Unit tests: auth",
        (
            'Create tests/test_auth.py testing register_user, login_user, verify_token, '
            'invalid password'
        ),
        ("t04",),
        ("tests/test_auth.py",),
    ),
    (
        "t17",
        "Unit tests: task_repo",
        "Create tests/test_task_repo.py testing create, get, list, update, delete",
        ("t05",),
        ("tests/test_task_repo.py",),
    ),
    (
        "t18",
        "Unit tests: filters & validators",
        "Create tests/test_filters.py testing filter_tasks and validate_task_payload",
        ("t06", "t11"),
        ("tests/test_filters.py",),
    ),
    (
        "t19",
        "Unit tests: comments & audit",
        (
            'Create tests/test_comments_audit.py testing add_comment, list_comments, '
            'log_action, list_audit'
        ),
        ("t07", "t08"),
        ("tests/test_comments_audit.py",),
    ),
    (
        "t20",
        "Unit tests: stats & export/import",
        "Create tests/test_stats_io.py testing compute_stats, export_tasks_json, import_tasks_json",
        ("t09", "t10"),
        ("tests/test_stats_io.py",),
    ),
    (
        "t21",
        "Integration tests: API auth & tasks",
        (
            'Create tests/test_api_integration.py starting create_server on ephemeral port '
            'and testing /health, register, login, create/list tasks via urllib'
        ),
        ("t14",),
        ("tests/test_api_integration.py",),
    ),
    (
        "t22",
        "E2E test: Web UI & full workflow",
        (
            'Create tests/test_e2e_web.py verifying GET / returns TaskFlow Pro HTML and full '
            'task lifecycle works'
        ),
        ("t14",),
        ("tests/test_e2e_web.py",),
    ),
    (
        "t23",
        "Project README documentation",
        (
            'Create README.md documenting TaskFlow Pro features, architecture, and how to '
            'run tests and server'
        ),
        ("t14",),
        ("README.md",),
    ),
    (
        "t24",
        "REST API documentation",
        "Create docs/API.md documenting all REST endpoints, auth headers, and JSON payloads",
        ("t13",),
        ("docs/API.md",),
    ),
    (
        "t25",
        "Final full-suite smoke check",
        (
            'Create tests/test_smoke_all.py verifying package imports and end-to-end DB + '
            'API readiness'
        ),
        ("t21", "t22", "t23", "t24"),
        ("tests/test_smoke_all.py",),
    ),
]


def run_25_task_campaign() -> dict:
    sandbox = (
        Path(os.environ.get("AGF_PROJECTS_ROOT", Path(__file__).resolve().parents[2]))
        / "_validation-sandbox"
    )
    repo = sandbox / "taskflow-pro"
    state_dir = sandbox / "taskflow-state"
    if state_dir.exists():
        shutil.rmtree(state_dir)
    _init_repo(repo)

    # Register via V2BackendBridge (same backend used by AGF Desktop)
    desktop_src = (
        Path(os.environ.get("AGF_PROJECTS_ROOT", Path(__file__).resolve().parents[2]))
        / "AGF-Desktop/src"
    )
    if str(desktop_src) not in sys.path:
        sys.path.insert(0, str(desktop_src))
    from agf_desktop.v2_bridge import V2BackendBridge

    bridge = V2BackendBridge(state_dir)
    bridge.create_project({"name": "TaskFlow Pro", "repository": str(repo)})
    bridge.update_policy(
        {"additional_cost_eur_limit": 0.0, "max_workers": 2, "private_repo": False}
    )

    store = bridge.store
    router = bridge.router
    m = store.create_mission(
        objective=(
            'Build TaskFlow Pro: Python REST API, SQLite, local auth, task management, Web '
            'UI, docs, and tests'
        ),
        repository=str(repo),
        allowed_paths=["src/taskflow/", "tests/", "README.md", "docs/"],
        acceptance_criteria=["all 25 tasks complete", "pytest passes", "7-phase review passes"],
        metadata={"private_repo": False},
    )
    for tid, title, desc, deps, allowed in TASKS_SPEC:
        store.upsert_task(
            m.mission_id,
            task_id=tid,
            title=title,
            description=desc,
            depends_on=deps,
            allowed_paths=allowed,
        )

    t0 = time.monotonic()
    # Wave 1: Run first 12 tasks, then simulate controlled mid-campaign interruption & checkpoint
    # recovery
    engine = AutonomousMissionEngine(store, router, max_workers=2, max_task_attempts=3)
    partial_report = engine.run_mission(m.mission_id, max_tasks=12)
    assert partial_report.tasks_completed == 12, (
        f"expected 12 completed before interruption, got {partial_report.tasks_completed}"
    )

    # Controlled interruption -> RETRYING -> reload fresh MissionStore & Engine from disk -> resume
    # 13..25
    store.transition(
        m.mission_id, MissionStatus.RETRYING, reason="controlled mid-campaign interruption"
    )
    reloaded_store = MissionStore(state_dir)
    reloaded_router = ModelRouter(state_dir)
    cp = reloaded_store.latest_checkpoint(m.mission_id)
    assert cp is not None, "expected durable checkpoint before interruption"
    engine2 = AutonomousMissionEngine(
        reloaded_store, reloaded_router, max_workers=2, max_task_attempts=3
    )
    report = engine2.run_mission(m.mission_id)

    # Verify live pytest on generated TaskFlow Pro
    p = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q"], cwd=repo, capture_output=True, text=True
    )
    projections = store.export_projections(m.mission_id, state_dir / "projections")
    summary = {
        "mission_id": m.mission_id,
        "report": asdict(report),
        "pytest_returncode": p.returncode,
        "pytest_output": p.stdout.strip(),
        "duration_s": round(time.monotonic() - t0, 2),
        "projections": sorted(projections.keys()),
    }
    print(json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    res = run_25_task_campaign()
    if res["report"]["final_status"] != "COMPLETE" or res["pytest_returncode"] != 0:
        raise SystemExit(1)
