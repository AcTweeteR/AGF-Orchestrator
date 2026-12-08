"""Unit & local-service tests for TaskTier classifier, ModelRouter, 0-EUR policy, and escalation."""

from __future__ import annotations

from pathlib import Path

import pytest

from agf_orchestrator.model_router import (
    ModelRouter,
    PrivacyClass,
    ProviderCandidate,
    TaskTier,
    classify_task_tier,
    infer_task_type,
    probe_local_services,
)


def test_classify_task_tier() -> None:
    assert classify_task_tier("run pytest", deterministic_command=True) == TaskTier.TIER_0
    assert classify_task_tier("summarize README changes") == TaskTier.TIER_1
    assert classify_task_tier("add unit tests for calculator") == TaskTier.TIER_2
    assert (
        classify_task_tier("design architecture for system integration", file_count=8)
        == TaskTier.TIER_3
    )
    assert (
        classify_task_tier("fix security auth token redaction", risk_policy="critical")
        == TaskTier.TIER_4
    )


def test_fail_closed_zero_cost_and_privacy_gate(tmp_path: Path) -> None:
    candidates = [
        ProviderCandidate(
            provider_id="paid-api",
            adapter="openai",
            model="gpt-5",
            quota_group="paid",
            additional_cost_eur=0.05,
            zero_cost_verified=False,
            max_tier=TaskTier.TIER_4,
            privacy=PrivacyClass.SUBSCRIPTION_PRIVATE,
        ),
        ProviderCandidate(
            provider_id="unverified-free",
            adapter="openrouter",
            model="free-x",
            quota_group="openrouter_free",
            additional_cost_eur=0.0,
            zero_cost_verified=False,
            max_tier=TaskTier.TIER_3,
            privacy=PrivacyClass.PUBLIC_OR_ANONYMIZED,
        ),
        ProviderCandidate(
            provider_id="public-free-verified",
            adapter="openrouter",
            model="free-y",
            quota_group="openrouter_free",
            additional_cost_eur=0.0,
            zero_cost_verified=True,
            max_tier=TaskTier.TIER_3,
            privacy=PrivacyClass.PUBLIC_OR_ANONYMIZED,
        ),
        ProviderCandidate(
            provider_id="local-qwen",
            adapter="ollama",
            model="ollama/qwen3:14b",
            quota_group="local_ollama",
            additional_cost_eur=0.0,
            zero_cost_verified=True,
            max_tier=TaskTier.TIER_3,
            privacy=PrivacyClass.LOCAL_ONLY,
        ),
    ]
    router = ModelRouter(tmp_path, candidates=candidates)
    decision = router.select(tier=TaskTier.TIER_2, private_repo=True)
    assert decision.selected is not None
    assert decision.selected.provider_id == "local-qwen"
    rejected = dict(decision.rejected)
    assert rejected["paid-api"] == "cost_policy_denied"
    assert rejected["unverified-free"] == "cost_policy_denied"
    assert rejected["public-free-verified"] == "privacy_denied_for_private_repo"


def test_shared_quota_group_and_escalation(tmp_path: Path) -> None:
    router = ModelRouter(tmp_path)
    # Text completion is not a repository tool harness. The actual choice
    # can depend on locally installed and eligible tool agents.
    d1 = router.select(tier=TaskTier.TIER_2, require_tools=True)
    assert d1.selected is not None
    assert d1.selected.adapter in {"codex", "opencode"}
    assert all(c.adapter in {"codex", "opencode"} for c in d1.fallback_chain)
    assert dict(d1.rejected).get("ollama-qwen3.5-9b") == "tools_required"

    # Escalate after failure -> reaches higher tier (codex-cli / opencode-chatgpt)
    d2 = router.escalate(
        current_tier=TaskTier.TIER_2,
        failed_provider_id="opencode-ollama-9b",
        require_tools=True,
    )
    assert d2.selected is not None
    assert d2.selected.provider_id != "opencode-ollama-9b"

    # Exhausting chatgpt_plus via codex-cli blocks TIER_4
    codex = next(c for c in router.candidates if c.provider_id == "codex-cli")
    router.record_outcome(
        codex, success=False, error_message="HTTP 429 quota exceeded", http_status=429
    )
    d4 = router.select(tier=TaskTier.TIER_4, require_tools=True)
    assert d4.selected is None
    rejected = dict(d4.rejected)
    assert rejected["codex-cli"] == "quota_group_exhausted:chatgpt_plus"


def test_probe_local_services_live() -> None:
    status = probe_local_services()
    if not status["ollama"]["healthy"] or not status["omniroute"]["healthy"]:
        pytest.skip("requires the local Ollama and OmniRoute services")
    assert status["ollama"]["healthy"] is True
    assert status["omniroute"]["healthy"] is True


def test_task_type_evidence_routing_and_manual_override(tmp_path: Path) -> None:
    assert infer_task_type("Add types", "TypeScript interfaces", ("src/types.ts",)) == "typescript"
    assert infer_task_type("Fix Bug #2", "Fix SQL injection", ("src/db.py",)) == "bugfix_refactor"
    assert infer_task_type("Unit tests", "Add pytest suite", ("tests/test_core.py",)) == "unit_test"

    router = ModelRouter(tmp_path)
    small = next(c for c in router.candidates if c.provider_id == "ollama-qwen3.5-9b")
    codex = next(c for c in router.candidates if c.provider_id == "codex-cli")

    # Record 2 failures on unit_test for small 9B model (circuit still closed at threshold=3)
    router.record_outcome(
        small, success=False, latency_ms=5000.0, task_type="unit_test", retried=True
    )
    router.record_outcome(
        small, success=False, latency_ms=5000.0, task_type="unit_test", retried=True
    )
    router.record_outcome(codex, success=True, latency_ms=3000.0, task_type="unit_test")

    decision = router.select(tier=TaskTier.TIER_2, task_type="unit_test", private_repo=True)
    assert decision.selected is not None
    assert decision.selected.provider_id != "ollama-qwen3.5-9b"

    manual = router.select(
        tier=TaskTier.TIER_2,
        task_type="greenfield_code",
        manual_provider_id="codex-cli",
        private_repo=True,
    )
    assert manual.selected is not None
    assert manual.selected.provider_id == "codex-cli"

    report = router.efficiency_report()
    assert report["additional_cost_eur"] == 0.0
    assert any(row["task_type"] == "unit_test" for row in report["by_task_type"])


def test_router_rejects_unverified_indirect_omniroute_providers(tmp_path: Path) -> None:
    indirect = ProviderCandidate(
        provider_id="omniroute-ddgw-mini",
        adapter="omniroute",
        model="ddgw/gpt-5.4-mini",
        quota_group="omniroute_ddgw",
        additional_cost_eur=0.0,
        zero_cost_verified=True,
        max_tier=TaskTier.TIER_3,
        privacy=PrivacyClass.PUBLIC_OR_ANONYMIZED,
    )
    router = ModelRouter(tmp_path, candidates=[indirect])
    decision = router.select(tier=TaskTier.TIER_2, private_repo=False)
    assert decision.selected is None
    assert dict(decision.rejected)["omniroute-ddgw-mini"] == "unverified_indirect_provider"


def test_dynamic_local_model_discovery_and_manual_override(tmp_path: Path) -> None:
    from agf_orchestrator.model_router import discover_local_candidates

    services = {
        "ollama": {"healthy": True, "models": ["qwen2.5-coder:14b", "nomic-embed-text:latest"]},
        "lmstudio": {"healthy": True, "models": ["deepseek-r1-distill-qwen-7b", "bge-small-en"]},
        "omniroute": {"healthy": False},
    }
    discovered, installed = discover_local_candidates(services)
    assert installed == {"qwen2.5-coder:14b", "nomic-embed-text:latest"}
    ids = {c.provider_id for c in discovered}
    assert "ollama-qwen2.5-coder-14b" in ids
    assert "lmstudio-deepseek-r1-distill-qwen-7b" in ids
    assert not any("nomic-embed" in pid or "bge-" in pid for pid in ids)
    assert all(c.additional_cost_eur == 0.0 and c.zero_cost_verified for c in discovered)

    router = ModelRouter(tmp_path / "state")
    router.refresh_dynamic_models(services)
    dec = router.select(
        tier=TaskTier.TIER_3,
        private_repo=True,
        manual_provider_id="lmstudio-deepseek-r1-distill-qwen-7b",
    )
    assert dec.selected is not None
    assert dec.selected.provider_id == "lmstudio-deepseek-r1-distill-qwen-7b"
    dec_ol = router.select(
        tier=TaskTier.TIER_4, private_repo=True, manual_provider_id="qwen2.5-coder:14b"
    )
    assert dec_ol.selected is not None
    assert dec_ol.selected.provider_id == "ollama-qwen2.5-coder-14b"
