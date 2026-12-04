import json
import sqlite3
import subprocess
import sys

import pytest

from agf_orchestrator.mission_engine import AutonomousMissionEngine
from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.model_router import ModelRouter
from agf_orchestrator.repo_inventory import extract_verifiable_criteria
from agf_orchestrator.sqlite_runtime import ClosingConnection, connect_state


def test_connections_close_on_commit_and_rollback(tmp_path):
    p = tmp_path / "test.sqlite3"
    with connect_state(p) as conn:
        conn.execute("create table proof (n integer)")
        conn.execute("insert into proof values (1)")
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("select 1")
    with pytest.raises(RuntimeError):
        with connect_state(p) as conn2:
            conn2.execute("insert into proof values (2)")
            raise RuntimeError("abort")
    with pytest.raises(sqlite3.ProgrammingError):
        conn2.execute("select 1")
    with connect_state(p) as conn3:
        assert conn3.execute("select n from proof").fetchall()[0][0] == 1
        assert conn3.execute("select count(*) from proof").fetchone()[0] == 1


def test_setup_cantopen_retries_and_closes(tmp_path, monkeypatch):
    original = sqlite3.connect
    created = []

    class Flaky(ClosingConnection):
        def execute(self, sql, *args, **kwargs):
            if len(created) == 1 and sql == "PRAGMA journal_mode":
                exc = sqlite3.OperationalError("unable to open database file")
                exc.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
                raise exc
            return super().execute(sql, *args, **kwargs)

    def connect(*args, **kwargs):
        kwargs["factory"] = Flaky
        conn = original(*args, **kwargs)
        created.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    with connect_state(tmp_path / "test.sqlite3") as conn:
        assert conn.execute("select 1").fetchone()[0] == 1
    assert len(created) == 2
    for old in created:
        with pytest.raises(sqlite3.ProgrammingError):
            old.execute("select 1")


def test_low_fd_concurrent_store(tmp_path):
    code = """
import resource, sys
from concurrent.futures import ThreadPoolExecutor
from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.model_router import ModelRouter
resource.setrlimit(resource.RLIMIT_NOFILE, (64, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
s=MissionStore(sys.argv[1]); r=ModelRouter(sys.argv[1])
m=s.create_mission(objective='test',repository=sys.argv[1])
def work(i):
    for j in range(60):
        s.get_mission(m.mission_id)
        s.list_tasks(m.mission_id)
        r.active_quota_suspensions()
        s.touch_heartbeat(m.mission_id,pid=123)
with ThreadPoolExecutor(max_workers=4) as ex:
    list(ex.map(work,range(4)))
with s._connect() as conn:
    assert conn.execute('pragma quick_check').fetchone()[0]=='ok'
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_explicit_spanish_criteria_not_prose():
    objective = (
        "1. OBJETIVO PRINCIPAL\nCriterios de aceptación de todos.\n* Ollama\n"
        "2. CRITERIOS DEFINITIVOS DE FINALIZACIÓN\n\nSe exige:\n\n"
        "1. Prueba A.\n2. Prueba B.\n\nNo declarar COMPLETE.\n"
        "3. INFORME FINAL\n* Informe."
    )
    assert [c["description"] for c in extract_verifiable_criteria(objective)] == [
        "Prueba A.",
        "Prueba B.",
    ]


def test_complex_plan_coverage_and_rejection(tmp_path, monkeypatch):
    from agf_orchestrator import mission_engine as mod

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    (repo / "README.md").write_text("proof\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "init",
        ],
        check=True,
        capture_output=True,
    )
    store = MissionStore(tmp_path / "state")
    router = ModelRouter(tmp_path / "state")
    criteria = [f"Requirement {i}" for i in range(9)]
    calls = []

    def plan(model, prompt, **kwargs):
        group = json.loads(
            prompt.split("Required group: ", 1)[1].split("\nSafe tracked paths:", 1)[0]
        )
        calls.append(group)
        return json.dumps(
            {
                "tasks": [
                    {
                        "title": "Test " + c["criterion_id"],
                        "description": "Verify " + c["description"],
                        "criterion_ids": [c["criterion_id"]],
                        "allowed_paths": ["README.md"],
                    }
                    for c in group
                ]
            }
        )

    monkeypatch.setattr(mod, "_ollama_direct_complete", plan)
    monkeypatch.setattr(mod, "_lmstudio_direct_complete", plan)
    for candidate in router.candidates:
        if candidate.adapter != "ollama":
            router.disable_provider(candidate.provider_id)
    m = store.create_mission(
        objective="Complex proof", repository=str(repo), acceptance_criteria=criteria
    )
    tasks = AutonomousMissionEngine(store, router).plan_mission(m.mission_id)
    assert len(tasks) == 9 and len(calls) == 3
    assert store.latest_checkpoint(m.mission_id, stage="COMPLEX_PLAN_COVERAGE").state_snapshot[
        "covered"
    ] == [f"c{i:02d}" for i in range(1, 10)]
    assert all(t.allowed_paths == ("README.md",) for t in tasks)
    monkeypatch.setattr(mod, "_ollama_direct_complete", lambda *a, **k: '{"tasks":[]}')
    bad = store.create_mission(
        objective="Other proof", repository=str(repo), acceptance_criteria=criteria
    )
    assert AutonomousMissionEngine(store, router).plan_mission(bad.mission_id) == []
    assert store.get_mission(bad.mission_id).status.value == "WAITING_FOR_PROVIDER"


def test_complex_planner_escalates_to_subscription_codex(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agf_orchestrator import mission_engine as mod

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    (repo / "README.md").write_text("proof\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "init",
        ],
        check=True,
        capture_output=True,
    )
    store = MissionStore(tmp_path / "state")
    router = ModelRouter(tmp_path / "state")
    for candidate in router.candidates:
        if candidate.adapter not in {"ollama", "codex"}:
            router.disable_provider(candidate.provider_id)
    monkeypatch.delenv("AGF_LOCAL_ONLY", raising=False)
    m = store.create_mission(
        objective="Complex proof",
        repository=str(repo),
        acceptance_criteria=[f"Requirement {i}" for i in range(8)],
    )
    for i in range(2):
        store.record_evidence(
            m.mission_id,
            kind="planning_attempt",
            passed=False,
            summary="timed out",
            details={"provider": "ollama-qwen3.5-9b", "criteria": ["c01", "c02", "c03", "c04"]},
        )
    called = []

    def rows(prompt):
        group = json.loads(
            prompt.split("Required group: ", 1)[1].split("\nSafe tracked paths:", 1)[0]
        )
        return json.dumps(
            {
                "tasks": [
                    {
                        "title": "Test",
                        "description": "Verify",
                        "criterion_ids": [c["criterion_id"] for c in group],
                        "allowed_paths": ["README.md"],
                    }
                ]
            }
        )

    def codex(self, prompt, repository, **kwargs):
        assert kwargs["sandbox"] == "read-only" and kwargs["subscription_only"]
        assert repository == str(repo)
        called.append("codex")
        return SimpleNamespace(exit_code=0, final_message=rows(prompt))

    def local(model, prompt, **kwargs):
        called.append("local")
        return rows(prompt)

    monkeypatch.setattr(mod.CodexAdapter, "execute", codex)
    monkeypatch.setattr(mod, "_ollama_direct_complete", local)
    tasks = AutonomousMissionEngine(store, router).plan_mission(m.mission_id)
    assert len(tasks) == 2
    assert called[0] == "codex"
    assert store.latest_checkpoint(m.mission_id, stage="COMPLEX_PLAN_COVERAGE")


def test_worker_identity_uses_stable_locale(monkeypatch):
    from types import SimpleNamespace

    from agf_orchestrator import process_safety as p

    calls = []

    def fake_run(args, **kwargs):
        assert kwargs["env"]["LC_ALL"] == "C"
        calls.append(args)
        return SimpleNamespace(
            returncode=0,
            stdout="501 Mon Nov 30 11:58:42 2026 "
            + ("python -m agf_desktop.bg_worker --mission-id mission-x" if "-ww" in args else ""),
        )

    monkeypatch.setattr(p.subprocess, "run", fake_run)
    monkeypatch.setattr(p.os, "kill", lambda *a: None)
    monkeypatch.setattr(p.os, "getuid", lambda: 501)
    uid, token = p.capture_process_token(123)
    assert p.is_verified_worker_alive(
        {"pid": 123, "uid": uid, "process_start_token": token, "mission_id": "mission-x"}
    )
    assert len(calls) == 2
