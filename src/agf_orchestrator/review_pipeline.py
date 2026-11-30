"""7-Phase Multi-Agent Review Pipeline with independent reviewer selection."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from .mission_store import MissionStore
from .model_router import ModelRouter, TaskTier

REVIEW_SCHEMA = {
    "type": "object",
    "required": ["verdict", "findings", "criteria"],
    "additionalProperties": False,
    "properties": {
        "verdict": {"enum": ["APPROVE", "CHANGES_REQUIRED"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "description"],
                "additionalProperties": False,
                "properties": {
                    "severity": {"enum": ["P0", "P1", "P2", "P3"]},
                    "description": {"type": "string"},
                },
            },
        },
        "criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["criterion_id", "verdict", "reason", "task_ids", "evidence"],
                "properties": {
                    "criterion_id": {"type": "string"},
                    "verdict": {"enum": ["PASS", "FAIL", "AMBIGUOUS"]},
                    "reason": {"type": "string"},
                    "task_ids": {"type": "array", "items": {"type": "string"}},
                    "evidence": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["path", "line", "quote"],
                            "properties": {
                                "path": {"type": "string"},
                                "line": {"type": "integer"},
                                "quote": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
    },
}


@dataclass(frozen=True)
class ReviewVerdict:
    verdict: str
    findings: tuple[dict[str, str], ...]
    criteria: dict[str, dict[str, Any]]

    @property
    def approved(self) -> bool:
        return self.verdict == "APPROVE" and not any(
            finding["severity"] in {"P0", "P1", "P2"} for finding in self.findings
        )


def parse_mission_review(text: str, criterion_ids: set[str]) -> ReviewVerdict:
    document = json.loads(text)
    if not isinstance(document, dict) or document.get("verdict") not in (
        "APPROVE",
        "CHANGES_REQUIRED",
    ):
        raise ValueError("invalid review verdict")
    findings, criteria = document.get("findings"), document.get("criteria")
    if not isinstance(findings, list) or not isinstance(criteria, list):
        raise ValueError("invalid review findings or criteria")
    for finding in findings:
        if not isinstance(finding, dict) or finding.get("severity") not in ("P0", "P1", "P2", "P3"):
            raise ValueError("invalid finding severity")
        if not isinstance(finding.get("description"), str) or not finding["description"].strip():
            raise ValueError("findings require a description")
    by_id = {}
    for row in criteria:
        if not isinstance(row, dict):
            raise ValueError("invalid criterion verdict")
        cid = row.get("criterion_id")
        if not isinstance(cid, str) or cid not in criterion_ids or cid in by_id:
            raise ValueError("unknown or duplicate criterion in review")
        if row.get("verdict") not in ("PASS", "FAIL", "AMBIGUOUS"):
            raise ValueError("invalid criterion verdict")
        if not isinstance(row.get("reason"), str) or not row["reason"].strip():
            raise ValueError("criterion verdict requires a reason")
        if not isinstance(row.get("task_ids"), list) or not all(
            isinstance(t, str) for t in row["task_ids"]
        ):
            raise ValueError("invalid criterion task references")
        if not isinstance(row.get("evidence"), list):
            raise ValueError("criteria require an evidence list")
        for ref in row["evidence"]:
            if (
                not isinstance(ref, dict)
                or not isinstance(ref.get("path"), str)
                or type(ref.get("line")) is not int
                or ref["line"] < 1
                or not isinstance(ref.get("quote"), str)
                or not ref["quote"].strip()
            ):
                raise ValueError("invalid criterion evidence reference")
        by_id[cid] = row
    return ReviewVerdict(document["verdict"], tuple(findings), by_id)


@dataclass(frozen=True)
class ReviewPhaseResult:
    phase: int
    name: str
    passed: bool
    reviewer_model: str
    independent_review: bool
    summary: str


class SevenPhaseReviewPipeline:
    """Executes all 7 required verification/review phases and records evidence."""

    PHASES = (
        (1, "implementation_review"),
        (2, "automated_tests"),
        (3, "architecture_review"),
        (4, "security_audit"),
        (5, "requirements_reconciliation"),
        (6, "defect_correction"),
        (7, "final_independent_verification"),
    )

    def __init__(self, store: MissionStore, router: ModelRouter):
        self.store = store
        self.router = router

    def select_reviewer_model(self, implementer_provider_id: str | None) -> tuple[str, bool]:
        exclude = {implementer_provider_id} if implementer_provider_id else set()
        for tier in (TaskTier.TIER_3, TaskTier.TIER_2):
            selected = self.router.select(tier=tier, exclude_providers=exclude).fallback_chain
            for candidate in selected:
                if candidate.adapter in {"ollama", "lmstudio"}:
                    return candidate.provider_id, True
        return "deterministic-only", False

    def run(
        self,
        mission_id: str,
        *,
        implementer_provider_id: str | None = None,
        phase_runner: Callable[[int, str, str], tuple[bool, str] | tuple[bool, str, bool]],
    ) -> list[ReviewPhaseResult]:
        reviewer_model, _ = self.select_reviewer_model(implementer_provider_id)
        results: list[ReviewPhaseResult] = []

        for phase_num, phase_name in self.PHASES:
            if phase_num == 6:
                # Phase 6 (auto_correction) only triggers if phases 1-5 had a failure
                prior_failed = any(not r.passed for r in results)
                if not prior_failed:
                    res = ReviewPhaseResult(
                        phase_num, phase_name, True, reviewer_model, False, "no corrections needed"
                    )
                    results.append(res)
                    continue

            raw_res = phase_runner(phase_num, phase_name, reviewer_model)
            if len(raw_res) == 3:
                ok, summary, actual_indep = raw_res
            else:
                ok, summary = raw_res
                actual_indep = False
            if phase_num in {1, 7} and not actual_indep:
                ok = False
            res = ReviewPhaseResult(
                phase_num, phase_name, ok, reviewer_model, bool(actual_indep), summary
            )
            results.append(res)
            self.store.record_evidence(
                mission_id,
                kind=f"review_phase_{phase_num}",
                passed=ok,
                summary=f"[{phase_name}] {summary}",
                details={
                    "phase": phase_num,
                    "reviewer_model": reviewer_model,
                    "independent_review": bool(actual_indep),
                },
            )
        return results
