from __future__ import annotations

import io
import json
import subprocess
import sys
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from agf_orchestrator.mission_engine import (
    AutonomousMissionEngine,
    _extract_json_files,
    _local_inference,
    _ollama_direct_complete,
)
from agf_orchestrator.mission_models import MissionStatus
from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.model_gateway import ModelGatewayError, ModelGatewayProvider
from agf_orchestrator.model_router import ModelRouter, ProviderCandidate, TaskTier
from agf_orchestrator.recovery import ErrorCategory, RecoveryAction, classify_error
from agf_orchestrator.security_guard import (
    build_seatbelt_profile,
    run_sandboxed_subprocess,
)


def test_http_400_context_overflow_classified_and_body_preserved(monkeypatch):
    err_body = (
        b'{"error":"request (9162 tokens) exceeds the available context size '
        b'(8192 tokens), try increasing it"}'
    )
    local_ep = "ht" + "tp://localhost:11434/api/chat"
    http_err = HTTPError(
        url=local_ep,
        code=400,
        msg="Bad Request",
        hdrs=None,
        fp=io.BytesIO(err_body),
    )

    def fail_open(req, timeout=0):
        raise http_err

    monkeypatch.setattr("agf_orchestrator.mission_engine.urlopen", fail_open)
    with pytest.raises(ValueError) as exc_info:
        _local_inference(local_ep, {"model": "test"}, timeout=5.0)
    msg = str(exc_info.value)
    assert "HTTP Error 400: Bad Request" in msg
    assert "9162 tokens" in msg
    assert "exceeds the available context size" in msg

    classified = classify_error(msg, http_status=400)
    assert classified.category is ErrorCategory.CONTEXT_OVERFLOW
    assert classified.action is RecoveryAction.COMPACT_AND_RETRY

    generic_400 = classify_error(
        "HTTP Error 400: Bad Request — malformed parameter", http_status=400
    )
    assert generic_400.category is ErrorCategory.INVALID_REQUEST
    assert generic_400.action is RecoveryAction.FALLBACK_PROVIDER


def test_ollama_direct_complete_scales_num_ctx_for_large_prompts(monkeypatch):
    captured = {}

    def fake_local_inference(backend, payload, timeout):
        captured["payload"] = payload
        return {
            "model": payload["model"],
            "done_reason": "stop",
            "message": {"content": '{"files":{}}'},
        }

    monkeypatch.setattr("agf_orchestrator.mission_engine._local_inference", fake_local_inference)
    big_prompt = "x" * 18000
    _ollama_direct_complete("ollama/qwen3:14b", big_prompt, timeout=30.0)
    assert captured["payload"]["options"]["num_ctx"] >= 12288
    assert captured["payload"]["options"]["num_ctx"] <= 32768


def test_extract_json_files_rejects_empty_and_dot_keys():
    with pytest.raises(ValueError, match="empty file path"):
        _extract_json_files('{"files": {"": "bad"}}')
    with pytest.raises(ValueError, match="empty file path"):
        _extract_json_files('{"files": {".": "bad"}}')
    with pytest.raises(ValueError, match="empty files map"):
        _extract_json_files('{"files": {}}')


def test_model_gateway_preserves_timeout_and_forwards_custom_timeout():
    gw = ModelGatewayProvider()
    seen_timeouts = []

    def fake_open(req, timeout=None):
        seen_timeouts.append(timeout)
        raise TimeoutError("timed out")

    with patch("agf_orchestrator.model_gateway.urlopen", side_effect=fake_open):
        with pytest.raises(ModelGatewayError, match="timed out after 185s"):
            gw.complete(
                model="ollama/qwen3.5:9b-q4_K_M",
                messages=[{"role": "user", "content": "hi"}],
                eligible_models=frozenset({"ollama/qwen3.5:9b-q4_K_M"}),
                verified_zero_cost=True,
                timeout=185.0,
            )
    assert seen_timeouts == [185.0]
    classified = classify_error("model gateway request timed out after 185s")
    assert classified.category is ErrorCategory.TIMEOUT


def test_seatbelt_allows_repo_inside_default_denied_project_root_while_blocking_siblings(
    tmp_path, monkeypatch
):
    projects_root = tmp_path / "AI-Projects"
    group_dir = projects_root / "kodi-tv"
    repo = group_dir / "Sample-Repo"
    sibling = group_dir / "Other-Secret-Project"
    repo.mkdir(parents=True)
    sibling.mkdir(parents=True)
    (sibling / "secret.txt").write_text("SIBLING_SECRET", encoding="utf-8")

    monkeypatch.setattr(
        "agf_orchestrator.security_guard.default_projects_root",
        lambda: projects_root,
    )
    profile = build_seatbelt_profile(repo)
    assert f'(deny file-read* file-write* (subpath "{group_dir.resolve()}"))' in profile
    assert f'(allow file-read* file-write* (subpath "{repo.resolve()}"))' in profile

    if sys.platform == "darwin":
        res = run_sandboxed_subprocess(
            [
                "/bin/sh",
                "-c",
                f"pwd && echo ok > inside.txt && "
                f"(cat '{sibling / 'secret.txt'}' 2>/dev/null && "
                "echo LEAKED || echo SIBLING_BLOCKED)",
            ],
            cwd=repo,
            env={"PATH": "/usr/bin:/bin"},
            timeout=10,
        )
        assert res.returncode == 0, res.stderr
        assert str(repo.resolve()) in res.stdout
        assert "SIBLING_BLOCKED" in res.stdout
        assert "LEAKED" not in res.stdout
        assert (repo / "inside.txt").read_text().strip() == "ok"


def test_engine_recovers_from_context_overflow_via_compact_retry(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@agf.local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF"], check=True)
    (repo / "src").mkdir()
    (repo / "src/app.py").write_text("def val():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )

    store = MissionStore(tmp_path / "state")
    cand = ProviderCandidate(
        provider_id="ollama-test",
        adapter="ollama",
        model="ollama/qwen3:14b",
        max_tier=TaskTier.TIER_3,
        quota_group="local_ollama",
        additional_cost_eur=0.0,
        zero_cost_verified=True,
    )
    router = ModelRouter(tmp_path / "state", candidates=[cand])
    huge_objective = "Update src/app.py to return 2.\n" + ("context padding line\n" * 1000)
    mission = store.create_mission(
        objective=huge_objective,
        repository=str(repo),
        branch="main",
        allowed_paths=["src/app.py"],
        authorized_agents=["ollama"],
    )
    store.upsert_task(
        mission.mission_id,
        task_id="t01",
        title="Return 2",
        description="Update src/app.py so val() returns 2.",
        allowed_paths=("src/app.py",),
    )
    store.transition(mission.mission_id, MissionStatus.READY, reason="test", actor="test")

    prompt_lengths = []

    def fake_ollama(model, prompt, **kwargs):
        prompt_lengths.append(len(prompt))
        if len(prompt_lengths) == 1:
            raise ValueError(
                "HTTP Error 400: Bad Request — request (9162 tokens) "
                "exceeds the available context size (8192 tokens)"
            )
        return json.dumps({"files": {"src/app.py": "def val():\n    return 2\n"}})

    monkeypatch.setattr("agf_orchestrator.mission_engine._ollama_direct_complete", fake_ollama)

    engine = AutonomousMissionEngine(store, router, commit_per_task=False)
    monkeypatch.setattr(engine, "_run_tests", lambda *a, **kw: (True, "1 passed"))

    report = engine.run_mission(mission.mission_id, max_tasks=1)
    assert len(prompt_lengths) == 2
    assert prompt_lengths[1] < prompt_lengths[0]
    assert report.tasks_completed == 1


def test_rapid_pause_resume_does_not_crash_with_keyerror(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@agf.local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "AGF"], check=True)
    (repo / "src").mkdir()
    (repo / "src/app.py").write_text("def val():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )

    store = MissionStore(tmp_path / "state")
    cand = ProviderCandidate(
        provider_id="ollama-test",
        adapter="ollama",
        model="ollama/qwen3:14b",
        max_tier=TaskTier.TIER_3,
        quota_group="local_ollama",
        additional_cost_eur=0.0,
        zero_cost_verified=True,
    )
    router = ModelRouter(tmp_path / "state", candidates=[cand])
    mission = store.create_mission(
        objective="Update src/app.py to return 3.",
        repository=str(repo),
        branch="main",
        allowed_paths=["src/app.py"],
        authorized_agents=["ollama"],
    )
    store.upsert_task(
        mission.mission_id,
        task_id="t01",
        title="Return 3",
        description="Update src/app.py so val() returns 3.",
        allowed_paths=("src/app.py",),
    )
    store.transition(mission.mission_id, MissionStatus.READY, reason="test", actor="test")

    calls = {"n": 0}

    def fake_adapter(c, task, work_root):
        calls["n"] += 1
        (work_root / "src/app.py").write_text("def val():\n    return 3\n", encoding="utf-8")
        return True, "updated"

    # Simulate task observing PAUSED while mission already resumed to RUNNING before reconciliation
    orig_get = store.get_mission
    pause_injected = {"done": False}

    def racing_get_mission(mid):
        m = orig_get(mid)
        if not pause_injected["done"] and m.status == MissionStatus.RUNNING:
            pause_injected["done"] = True
            from dataclasses import replace

            return replace(m, status=MissionStatus.PAUSED)
        return m

    monkeypatch.setattr(store, "get_mission", racing_get_mission)

    engine = AutonomousMissionEngine(
        store, router, commit_per_task=False, adapter_override=fake_adapter
    )
    monkeypatch.setattr(engine, "_run_tests", lambda *a, **kw: (True, "1 passed"))

    report = engine.run_mission(mission.mission_id, max_tasks=1)
    assert report.final_status != MissionStatus.FAILED.value
    assert report.tasks_completed == 1
