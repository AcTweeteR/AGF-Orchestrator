import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agf_orchestrator.mission_engine import AutonomousMissionEngine
from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.model_router import ModelRouter, TaskTier, classify_task_tier, infer_task_type


def repo_fixture(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    (repo / "app.py").write_text("def add(a,b):\n    return a+b\n")
    (repo / ".env").write_text("API_KEY=example-fake-test-secret\n")
    (repo / "private.txt").write_text("password=example-test-secret\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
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
    return repo


def test_audit_semantics():
    assert (
        infer_task_type("Execute Comprehensive Audit and Classify Findings", "", ["docs/report.md"])
        == "repository_audit"
    )
    assert infer_task_type("Auditar integración", "", ["tests/test_a.py"]) == "repository_audit"
    assert (
        classify_task_tier("Execute Comprehensive Audit and Classify Findings") == TaskTier.TIER_3
    )


@pytest.mark.parametrize("valid", [True, False])
def test_read_only_audit_snapshot_and_citations(tmp_path, monkeypatch, valid):
    repo = repo_fixture(tmp_path)
    state = tmp_path / "state"
    s = MissionStore(state)
    router = ModelRouter(state)
    engine = AutonomousMissionEngine(s, router)
    m = s.create_mission(
        objective="Audit authorized source", repository=str(repo), allowed_paths=["app.py"]
    )
    t = s.upsert_task(m.mission_id, task_id="t01", title="Audit source", allowed_paths=["app.py"])
    candidate = next(c for c in router.candidates if c.adapter == "codex")

    def fake(self, prompt, repository, **kw):
        assert kw["sandbox"] == "read-only" and kw["subscription_only"]
        p = Path(repository)
        assert p != repo and (p / "app.py").is_file()
        assert not (p / ".env").exists() and not (p / "private.txt").exists()
        return SimpleNamespace(
            timed_out=False,
            exit_code=0,
            transport_error=None,
            invocation_verified=True,
            final_message=json.dumps(
                {
                    "summary": "Inspection",
                    "inspected": [
                        {
                            "path": "app.py",
                            "line": 2,
                            "quote": "return a+b" if valid else "invented",
                        }
                    ],
                    "findings": [],
                    "limitations": [],
                }
            ),
        )

    monkeypatch.setattr("agf_orchestrator.mission_engine.CodexAdapter.execute", fake)
    ok, detail = engine._audit_candidate(candidate, t, repo, "", 1)
    assert ok == valid, detail
    assert len(s.list_evidence(m.mission_id)) == 2 * int(valid)
    assert subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain"]) == b""


def test_codex_noop_rejected(tmp_path, monkeypatch):
    repo = repo_fixture(tmp_path)
    s = MissionStore(tmp_path / "state")
    router = ModelRouter(tmp_path / "state")
    engine = AutonomousMissionEngine(s, router)
    m = s.create_mission(
        objective="Implement change", repository=str(repo), allowed_paths=["app.py"]
    )
    t = s.upsert_task(
        m.mission_id, task_id="t01", title="Implement change", allowed_paths=["app.py"]
    )
    c = next(c for c in router.candidates if c.adapter == "codex")
    monkeypatch.setattr(
        "agf_orchestrator.mission_engine.CodexAdapter.execute",
        lambda *a, **kw: SimpleNamespace(
            timed_out=False,
            exit_code=0,
            transport_error=None,
            invocation_verified=True,
            final_message="done",
        ),
    )
    assert not engine._invoke_candidate(c, t, repo)[0]


def test_detect_official_unittest_command(tmp_path):
    repo = repo_fixture(tmp_path)
    (repo / "tests").mkdir()
    (repo / ".github/workflows").mkdir(parents=True)
    (repo / ".github/workflows/ci.yml").write_text(
        "steps:\n  - run: python -m unittest discover -s tests -v\n"
    )
    s = MissionStore(tmp_path / "state")
    router = ModelRouter(tmp_path / "state")
    assert AutonomousMissionEngine(s, router)._project_test_command(repo)[2:] == [
        "-m",
        "unittest",
        "discover",
        "-s",
        "tests",
        "-v",
    ]


def test_persistent_wait_budget(tmp_path):
    from agf_orchestrator.mission_models import MissionStatus

    repo = repo_fixture(tmp_path)
    state = tmp_path / "state"
    s = MissionStore(state)
    m = s.create_mission(objective="test recovery", repository=str(repo))
    s.transition(m.mission_id, MissionStatus.PLANNING, reason="test")
    for n in range(6):
        engine = AutonomousMissionEngine(MissionStore(state), ModelRouter(state))
        result = engine._defer_provider_wait(m.mission_id, "PLAN_RETRY", "same progress", "offline")
        if n < 5:
            assert result == MissionStatus.WAITING_FOR_PROVIDER
            s.transition(m.mission_id, MissionStatus.PLANNING, reason="retry")
        else:
            assert result == MissionStatus.HUMAN_REQUIRED
    assert s.latest_checkpoint(m.mission_id, stage="PLAN_RETRY").state_snapshot["count"] == 6


def test_replan_preserves_parent_and_successors(tmp_path):
    from agf_orchestrator.mission_models import MissionStatus, MissionTaskStatus
    from agf_orchestrator.parallel_executor import select_parallel_batch

    repo = repo_fixture(tmp_path)
    state = tmp_path / "state"
    s = MissionStore(state)
    router = ModelRouter(state)
    m = s.create_mission(
        objective="Audit and correct",
        repository=str(repo),
        allowed_paths=["app.py"],
        acceptance_criteria=["Audit complete"],
    )
    s.upsert_criterion(
        m.mission_id, criterion_id="c01", description="Audit complete", mandatory=True
    )
    parent = s.upsert_task(
        m.mission_id, task_id="t01", title="Audit source", allowed_paths=["app.py"]
    )
    s.upsert_task(
        m.mission_id, task_id="t02", title="Verify", depends_on=["t01"], allowed_paths=["app.py"]
    )
    s.transition(m.mission_id, MissionStatus.READY, reason="test")
    s.transition(m.mission_id, MissionStatus.RUNNING, reason="test")
    ev = s.record_evidence(
        m.mission_id,
        kind="repository_audit",
        passed=True,
        summary="finding",
        details={
            "task_id": "t01",
            "findings": [
                {
                    "path": "app.py",
                    "line": 2,
                    "quote": "return a+b",
                    "severity": "P2",
                    "description": "Example finding",
                }
            ],
            "uncovered_files": [],
        },
    )
    engine = AutonomousMissionEngine(s, router)
    assert engine._schedule_audit_repairs(m, parent, repo, ev)
    assert not engine._schedule_audit_repairs(m, parent, repo, ev)
    tasks = s.list_tasks(m.mission_id)
    repair = next(t for t in tasks if t.task_id.startswith("repair-"))
    assert repair.allowed_paths == ("app.py",)
    assert s.get_task(m.mission_id, "t01").depends_on == (repair.task_id,)
    assert s.get_task(m.mission_id, "t02").depends_on == ("t01",)
    assert select_parallel_batch(tasks) == [repair]
    assert len(s.list_criteria(m.mission_id)) == 1
    s.upsert_task(
        m.mission_id,
        task_id=repair.task_id,
        title=repair.title,
        description=repair.description,
        allowed_paths=repair.allowed_paths,
        status=MissionTaskStatus.COMPLETE,
    )
    assert [t.task_id for t in select_parallel_batch(s.list_tasks(m.mission_id))] == ["t01"]


def test_audit_replan_refuses_outside_scope(tmp_path):
    repo = repo_fixture(tmp_path)
    s = MissionStore(tmp_path / "state")
    router = ModelRouter(tmp_path / "state")
    m = s.create_mission(
        objective="Audit authorized source", repository=str(repo), allowed_paths=["app.py"]
    )
    t = s.upsert_task(m.mission_id, task_id="t01", title="Audit", allowed_paths=["app.py"])
    ev = s.record_evidence(
        m.mission_id,
        kind="repository_audit",
        passed=True,
        summary="finding",
        details={
            "task_id": "t01",
            "findings": [{"path": "private.txt", "severity": "P1", "description": "Example"}],
        },
    )
    assert not AutonomousMissionEngine(s, router)._schedule_audit_repairs(m, t, repo, ev)
    assert len(s.list_tasks(m.mission_id)) == 1


def test_local_audit_validates_actual_quote_and_corrects_unique_offset(tmp_path, monkeypatch):
    repo = repo_fixture(tmp_path)
    s = MissionStore(tmp_path / "state")
    router = ModelRouter(tmp_path / "state")
    m = s.create_mission(
        objective="Audit authorized source", repository=str(repo), allowed_paths=["app.py"]
    )
    task = s.upsert_task(m.mission_id, task_id="t01", title="Audit", allowed_paths=["app.py"])
    c = next(c for c in router.candidates if c.provider_id == "ollama-qwen3.5-9b")

    def reply(model, prompt, **kwargs):
        assert "2:     return a+b" in prompt
        assert "example-fake-test-secret" not in prompt
        return json.dumps(
            {
                "summary": "Inspected",
                "findings": [],
                "limitations": [],
                "inspected": [{"path": "app.py", "line": 1, "quote": "2: return a+b"}],
            }
        )

    monkeypatch.setattr("agf_orchestrator.mission_engine._ollama_direct_complete", reply)
    engine = AutonomousMissionEngine(s, router)
    assert engine._audit_candidate(c, task, repo, "", 1)[0]
    ev = next(e for e in s.list_evidence(m.mission_id) if e.kind == "repository_audit_batch")
    assert ev.details["inspected"][0]["line"] == 2
    assert ev.details["inspected"][0]["reported_line"] == 1
    assert ev.details["segments"] == [{"path": "app.py", "start": 1, "end": 2}]


def test_codex_quota_message_preserved():
    from types import SimpleNamespace

    result = SimpleNamespace(
        transport_error="CODEX_PROCESS_FAILED",
        stderr_summary=(
            "MCP auth error 403\nERROR: You've hit your usage limit. "
            "Try again at Dec 10th, 2026 8:38 AM."
        ),
    )
    msg = AutonomousMissionEngine._codex_failure(result)
    assert "usage limit" in msg and "Dec 10th" in msg and "403" not in msg


def test_cleanup_preserves_unmerged_detached_commit(tmp_path):
    repo = repo_fixture(tmp_path)
    s = MissionStore(tmp_path / "state")
    engine = AutonomousMissionEngine(s, ModelRouter(tmp_path / "state"))
    checkout = engine._new_task_checkout(repo, "mission-test", branch="main")
    (checkout / "app.py").write_text("def add(a,b):\n    return a+b+1\n")
    subprocess.run(["git", "-C", str(checkout), "add", "app.py"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "partial",
        ],
        check=True,
        capture_output=True,
    )
    engine._remove_clean_checkout(repo, checkout)
    assert checkout.is_dir()
    assert "return a+b+1" in (checkout / "app.py").read_text()
    assert "return a+b+1" not in (repo / "app.py").read_text()


@pytest.mark.parametrize("line, expected", [(2, True), (99, False), (0, False)])
def test_local_audit_reference_contract(tmp_path, monkeypatch, line, expected):
    repo = repo_fixture(tmp_path)
    s = MissionStore(tmp_path / "state")
    r = ModelRouter(tmp_path / "state")
    m = s.create_mission(objective="Audit source", repository=str(repo), allowed_paths=["app.py"])
    t = s.upsert_task(m.mission_id, task_id="t01", title="Audit", allowed_paths=["app.py"])
    c = next(c for c in r.candidates if c.provider_id == "ollama-qwen3.5-9b")

    def reply(model, prompt, **kwargs):
        item = kwargs["response_schema"]["properties"]["inspected"]["items"]
        assert "quote" not in item["required"]
        assert item["properties"]["path"]["enum"] == ["app.py"]
        assert item["properties"]["line"]["enum"] == [1, 2]
        assert kwargs["response_schema"]["properties"]["inspected"]["minItems"] == 1
        return json.dumps(
            {
                "summary": "Inspected source",
                "findings": [],
                "limitations": [],
                "inspected": [{"path": "app.py", "line": line}],
            }
        )

    monkeypatch.setattr("agf_orchestrator.mission_engine._ollama_direct_complete", reply)
    ok, detail = AutonomousMissionEngine(s, r)._audit_candidate(c, t, repo, "", 1)
    assert ok == expected, detail
    if ok:
        ev = next(e for e in s.list_evidence(m.mission_id) if e.kind == "repository_audit_batch")
        assert ev.details["inspected"][0]["quote"] == "return a+b"
        assert ev.details["inspected"][0]["citation_source"] == "engine_resolved_model_line"


def test_audit_compaction_classifies_recoverable_content_failures():
    classify = AutonomousMissionEngine._audit_compaction_failure
    assert classify("Ollama exhausted the response budget")
    assert classify("invalid audit evidence: citation outside scope")
    assert classify("audit batch lacks individual evidence for 2 files")
    assert not classify("subscription usage limit")
    assert not classify("agent changed checkout HEAD; commits preserved")


def test_project_tests_use_disposable_home_and_project_pythonpath(tmp_path, monkeypatch):
    repo = repo_fixture(tmp_path)
    (repo / "src").mkdir()
    s = MissionStore(tmp_path / "state")
    r = ModelRouter(tmp_path / "state")
    seen = []

    def run(cmd, *, cwd, env, **kwargs):
        home = Path(env["HOME"])
        assert home.is_dir() and home != Path.home()
        assert home.parent in kwargs["allowed_write_dirs"]
        assert env["PYTHONNOUSERSITE"] == "1"
        assert env["PYTHONPATH"].split(__import__("os").pathsep) == [str(repo / "src"), str(repo)]
        seen.append(home)
        return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

    monkeypatch.setattr("agf_orchestrator.mission_engine.run_sandboxed_subprocess", run)
    assert AutonomousMissionEngine(s, r)._run_tests(repo)[0]
    assert len(seen) == 1 and not seen[0].exists()


def test_audit_limitations_distinguish_covered_scope_from_unknowns():
    resolve = AutonomousMissionEngine._unresolved_audit_limitations
    notes = [
        {"kind": "BATCH_SCOPE", "description": "Other source segments not supplied"},
        {"kind": "UNRESOLVED", "description": "Runtime behavior not confirmed"},
        "Legacy unstructured caveat",
        {"kind": "BATCH_SCOPE", "description": "Other source segments not supplied"},
    ]
    assert len(resolve(notes, ["later.py"])) == 3
    assert resolve(notes, []) == ["Runtime behavior not confirmed", "Legacy unstructured caveat"]


def test_audit_persists_scope_notes_without_permanent_block(tmp_path, monkeypatch):
    repo = repo_fixture(tmp_path)
    s = MissionStore(tmp_path / "state")
    r = ModelRouter(tmp_path / "state")
    m = s.create_mission(objective="Audit source", repository=str(repo), allowed_paths=["app.py"])
    t = s.upsert_task(m.mission_id, task_id="t01", title="Audit", allowed_paths=["app.py"])
    c = next(c for c in r.candidates if c.provider_id == "ollama-qwen3.5-9b")
    monkeypatch.setattr(
        "agf_orchestrator.mission_engine._ollama_direct_complete",
        lambda *a, **kw: json.dumps(
            {
                "summary": "Inspected",
                "findings": [],
                "inspected": [{"path": "app.py", "line": 2}],
                "limitations": [{"kind": "BATCH_SCOPE", "description": "No other source supplied"}],
            }
        ),
    )
    assert AutonomousMissionEngine(s, r)._audit_candidate(c, t, repo, "", 1)[0]
    ev = next(e for e in s.list_evidence(m.mission_id) if e.kind == "repository_audit")
    assert ev.details["limitations"] == []
    assert ev.details["batch_limitations"][0]["kind"] == "BATCH_SCOPE"
    assert ev.details["finding_status"] == "SOURCE_REFERENCED_CANDIDATES"


@pytest.mark.parametrize(
    "verdict, expected", [("PASS", "SUPPORTED"), ("FAIL", "REFUTED"), ("AMBIGUOUS", "UNRESOLVED")]
)
def test_audit_claim_is_independently_adjudicated(tmp_path, monkeypatch, verdict, expected):
    from agf_orchestrator.review_pipeline import ReviewVerdict

    repo = repo_fixture(tmp_path)
    s = MissionStore(tmp_path / "state")
    r = ModelRouter(tmp_path / "state")
    m = s.create_mission(objective="Audit source", repository=str(repo), allowed_paths=["app.py"])
    t = s.upsert_task(m.mission_id, task_id="t01", title="Audit", allowed_paths=["app.py"])
    c = next(c for c in r.candidates if c.provider_id == "ollama-qwen3.5-9b")
    independent = next(c for c in r.candidates if c.provider_id == "ollama-qwen3-14b")
    monkeypatch.setattr(
        "agf_orchestrator.mission_engine._ollama_direct_complete",
        lambda *a, **kw: json.dumps(
            {
                "summary": "Candidate defect",
                "inspected": [{"path": "app.py", "line": 2}],
                "findings": [
                    {"path": "app.py", "line": 2, "severity": "P1", "description": "Example claim"}
                ],
                "limitations": [],
            }
        ),
    )
    engine = AutonomousMissionEngine(s, r)

    def assess(mission, prompt, ids, *, defer, approval_is_supported, excluded_models):
        assert excluded_models == {c.model}
        cid = next(iter(ids))
        answer = ReviewVerdict(
            "APPROVE",
            (),
            {
                cid: {
                    "criterion_id": cid,
                    "verdict": verdict,
                    "reason": "Independent assessment",
                    "task_ids": [],
                    "evidence": [
                        {"path": "app.py", "line": 1, "quote": "def add(a,b):"}
                        if verdict == "FAIL"
                        else {"path": "app.py", "line": 2, "quote": "return a+b"}
                    ],
                }
            },
        )
        assert approval_is_supported(answer)
        return answer, "executed", independent, False

    monkeypatch.setattr(engine, "_invoke_independent_reviewer", assess)
    assert engine._audit_candidate(c, t, repo, "", 1)[0]
    evidence = s.list_evidence(m.mission_id)
    adjudication = next(e for e in evidence if e.kind == "repository_audit_adjudication")
    aggregate = next(e for e in evidence if e.kind == "repository_audit")
    assert adjudication.details["disposition"] == expected
    assert len(aggregate.details["candidate_findings"]) == 1
    assert len(aggregate.details["findings"]) == int(expected == "SUPPORTED")
    assert bool(aggregate.details["limitations"]) == (expected == "UNRESOLVED")
    assert aggregate.details["pending_adjudications"] == []


def test_audit_claim_without_independent_review_is_not_repairable(tmp_path, monkeypatch):
    repo = repo_fixture(tmp_path)
    s = MissionStore(tmp_path / "state")
    r = ModelRouter(tmp_path / "state")
    m = s.create_mission(objective="Audit source", repository=str(repo), allowed_paths=["app.py"])
    t = s.upsert_task(m.mission_id, task_id="t01", title="Audit", allowed_paths=["app.py"])
    c = next(c for c in r.candidates if c.provider_id == "ollama-qwen3.5-9b")
    monkeypatch.setattr(
        "agf_orchestrator.mission_engine._ollama_direct_complete",
        lambda *a, **kw: json.dumps(
            {
                "summary": "Candidate",
                "inspected": [{"path": "app.py", "line": 2}],
                "findings": [
                    {"path": "app.py", "line": 2, "severity": "P0", "description": "Example claim"}
                ],
                "limitations": [],
            }
        ),
    )
    engine = AutonomousMissionEngine(s, r)
    monkeypatch.setattr(
        engine, "_invoke_independent_reviewer", lambda *a, **kw: (None, "offline", None, True)
    )
    assert engine._audit_candidate(c, t, repo, "", 1)[0]
    aggregate = next(e for e in s.list_evidence(m.mission_id) if e.kind == "repository_audit")
    assert aggregate.details["findings"] == []
    assert aggregate.details["pending_adjudications"]
    assert not engine._schedule_audit_repairs(m, t, repo, aggregate)
    assert not engine._audit_candidate(c, t, repo, "", 1)[0]


def test_audit_refutation_requires_counterevidence(tmp_path, monkeypatch):
    from agf_orchestrator.review_pipeline import ReviewVerdict

    repo = repo_fixture(tmp_path)
    s = MissionStore(tmp_path / "state")
    r = ModelRouter(tmp_path / "state")
    m = s.create_mission(objective="Audit source", repository=str(repo), allowed_paths=["app.py"])
    t = s.upsert_task(m.mission_id, task_id="t01", title="Audit", allowed_paths=["app.py"])
    c = next(c for c in r.candidates if c.provider_id == "ollama-qwen3.5-9b")
    independent = next(c for c in r.candidates if c.provider_id == "ollama-qwen3-14b")
    claim = {
        "claim_id": "example",
        "path": "app.py",
        "line": 2,
        "quote": "return a+b",
        "description": "The code has a defect which must be investigated independently.",
        "severity": "P0",
        "author_model": c.model,
    }
    engine = AutonomousMissionEngine(s, r)

    def assess(mission, prompt, ids, *, defer, approval_is_supported, excluded_models):
        answer = ReviewVerdict(
            "APPROVE",
            (),
            {
                "example": {
                    "criterion_id": "example",
                    "verdict": "FAIL",
                    "reason": claim["description"],
                    "task_ids": [],
                    "evidence": [{"path": "app.py", "line": 2, "quote": "return a+b"}],
                }
            },
        )
        assert not approval_is_supported(answer)
        return answer, "unsupported", independent, False

    monkeypatch.setattr(engine, "_invoke_independent_reviewer", assess)
    assert (
        engine._adjudicate_audit_claim(m, t, claim, (repo / "app.py").read_text(), "baseline")
        is None
    )
    assert not any(e.kind == "repository_audit_adjudication" for e in s.list_evidence(m.mission_id))


def test_repeated_audit_content_failures_rotate_then_wait(tmp_path, monkeypatch):
    from collections import Counter

    from agf_orchestrator.mission_models import MissionStatus, MissionTaskStatus
    from agf_orchestrator.recovery import RecoveryAction

    repo = repo_fixture(tmp_path)
    state = tmp_path / "state"
    s = MissionStore(state)
    candidates = [
        c
        for c in ModelRouter(state).candidates
        if c.provider_id in {"ollama-qwen3.5-9b", "ollama-qwen3-14b"}
    ]
    assert len(candidates) == 2
    r = ModelRouter(state, candidates=candidates)
    m = s.create_mission(objective="Audit source", repository=str(repo), allowed_paths=["app.py"])
    s.upsert_task(m.mission_id, task_id="t01", title="Audit source", allowed_paths=["app.py"])
    calls = []
    engine = AutonomousMissionEngine(s, r)

    def fail(candidate, task, checkout, *args, **kwargs):
        calls.append(candidate.provider_id)
        return False, "invalid audit evidence: audit citation outside scope"

    monkeypatch.setattr(engine, "_invoke_candidate", fail)
    monkeypatch.setattr(r, "record_outcome", lambda *a, **kw: RecoveryAction.COMPACT_AND_RETRY)
    result = engine.run_mission(m.mission_id)
    assert result.final_status == MissionStatus.WAITING_FOR_PROVIDER.value
    assert Counter(calls) == {c.provider_id: 3 for c in candidates}
    assert s.get_task(m.mission_id, "t01").status == MissionTaskStatus.PENDING
    es = s.list_evidence(m.mission_id)
    assert len([e for e in es if e.kind == "audit_provider_rotation"]) == 2
    assert not any(e.kind == "repository_audit_batch" for e in es)
    assert s.latest_checkpoint(m.mission_id, stage="EXECUTION_RETRY").state_snapshot["count"] == 1
