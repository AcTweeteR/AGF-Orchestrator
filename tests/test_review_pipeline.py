"""Tests for 7-Phase Multi-Agent Review Pipeline and independent reviewer selection."""

from __future__ import annotations

from pathlib import Path

from agf_orchestrator.mission_store import MissionStore
from agf_orchestrator.model_router import ModelRouter
from agf_orchestrator.review_pipeline import SevenPhaseReviewPipeline


def test_seven_phase_review_enforces_independent_reviewer(tmp_path: Path) -> None:
    store = MissionStore(tmp_path)
    router = ModelRouter(tmp_path)
    m = store.create_mission(objective="Review test", repository=str(tmp_path))
    pipeline = SevenPhaseReviewPipeline(store, router)

    results = pipeline.run(
        m.mission_id,
        implementer_provider_id="codex-cli",
        phase_runner=lambda num, name, model: (True, f"{name} ok by {model}"),
    )
    assert len(results) == 7
    assert not results[0].passed and not results[-1].passed
    assert all(r.passed for r in results[1:-1])
    assert results[0].independent_review is False
    assert results[0].reviewer_model != "codex-cli"
    ev = store.list_evidence(m.mission_id)
    assert len(ev) == 7  # lack of independent review triggers phase 6
