"""Unit tests for AdaptiveContextManager."""

from __future__ import annotations

from pathlib import Path

from agf_orchestrator.context_manager import AdaptiveContextManager
from agf_orchestrator.mission_models import MissionTask, MissionTaskStatus
from agf_orchestrator.model_router import PrivacyClass, ProviderCandidate, TaskTier


def _make_task(
    task_id: str,
    allowed_paths: tuple[str, ...],
    depends_on: tuple[str, ...] = (),
) -> MissionTask:
    return MissionTask(
        mission_id="m-ctx",
        task_id=task_id,
        title=f"Task {task_id}",
        description="Implement or fix module",
        status=MissionTaskStatus.PENDING,
        depends_on=depends_on,
        allowed_paths=allowed_paths,
        assigned_agent=None,
        assigned_model=None,
        attempt=0,
        error=None,
    )


def _candidate(provider_id: str, adapter: str, model: str, ctx_win: int) -> ProviderCandidate:
    return ProviderCandidate(
        provider_id=provider_id,
        adapter=adapter,
        model=model,
        quota_group="test",
        additional_cost_eur=0.0,
        zero_cost_verified=True,
        max_tier=TaskTier.TIER_4,
        context_window=ctx_win,
        privacy=PrivacyClass.LOCAL_ONLY,
    )


def test_budget_scales_with_model_and_complexity() -> None:
    mgr = AdaptiveContextManager()
    t_multi = _make_task("t2", ("src/a.py", "src/b.py"), depends_on=("t1",))
    small = _candidate("ollama-9b", "ollama", "ollama/qwen3.5:9b-q4_K_M", 262144)
    mid = _candidate("ollama-14b", "ollama", "ollama/qwen3:14b", 40960)
    large_oc = _candidate("opencode-ds", "opencode", "opencode/deepseek-v4.1-flash-free", 128000)
    large_codex = _candidate("codex-cli", "codex", "gpt-5.6-sol", 200000)

    b_small = mgr.compute_budget_chars(small, t_multi, 12)
    b_mid = mgr.compute_budget_chars(mid, t_multi, 12)
    b_oc = mgr.compute_budget_chars(large_oc, t_multi, 12)
    b_codex = mgr.compute_budget_chars(large_codex, t_multi, 12)

    assert b_small < b_mid < b_oc < b_codex
    assert b_small >= 8000
    assert b_codex >= 42000


def test_build_context_prioritizes_target_and_import_neighbors_not_unrelated(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "money.py").write_text(
        "from app.tax import calc_tax\n\ndef total(x):\n    return x + calc_tax(x)\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "app" / "tax.py").write_text(
        "def calc_tax(x):\n    return round(x * 0.21, 2)\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "app" / "unrelated.py").write_text(
        "SECRET_UNRELATED_MARKER = 'should_not_be_dumped'\n",
        encoding="utf-8",
    )

    task = _make_task("t1", ("src/app/money.py",))
    cand = _candidate("ollama-9b", "ollama", "ollama/qwen3.5:9b-q4_K_M", 262144)
    ctx = AdaptiveContextManager().build_context(tmp_path, task, [task], cand)

    assert "--- src/app/money.py ---" in ctx
    assert "--- src/app/tax.py ---" in ctx
    assert "SECRET_UNRELATED_MARKER" not in ctx


def test_parse_context_request_and_extra_paths(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "helper.py").write_text("VALUE = 42\n", encoding="utf-8")
    (tmp_path / "src" / "main.py").write_text("pass\n", encoding="utf-8")

    mgr = AdaptiveContextManager()
    requested = mgr.parse_context_request(
        '```json\n{"request_context": ["src/helper.py", "../outside.py"]}\n```'
    )
    assert requested == ["src/helper.py"]

    task = _make_task("t1", ("src/main.py",))
    cand = _candidate("codex-cli", "codex", "gpt-5.6-sol", 200000)
    ctx = mgr.build_context(tmp_path, task, [task], cand, extra_requested_paths=requested)
    assert "--- src/helper.py ---" in ctx
    assert "VALUE = 42" in ctx
