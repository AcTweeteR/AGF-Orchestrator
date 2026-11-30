"""Canonical Mission Lifecycle models and state machine for AGF v2."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class MissionStatus(StrEnum):
    CREATED = "CREATED"
    PLANNING = "PLANNING"
    READY = "READY"
    RUNNING = "RUNNING"
    TESTING = "TESTING"
    REVIEWING = "REVIEWING"
    CORRECTING = "CORRECTING"
    VERIFYING = "VERIFYING"
    RETRYING = "RETRYING"
    PAUSED = "PAUSED"
    WAITING_FOR_PROVIDER = "WAITING_FOR_PROVIDER"
    HANDOFF_REQUIRED = "HANDOFF_REQUIRED"
    HUMAN_REQUIRED = "HUMAN_REQUIRED"
    COMPLETE = "COMPLETE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_MISSION_STATUSES: frozenset[MissionStatus] = frozenset(
    {
        MissionStatus.COMPLETE,
        MissionStatus.FAILED,
        MissionStatus.CANCELLED,
    }
)

ALLOWED_MISSION_TRANSITIONS: dict[MissionStatus, frozenset[MissionStatus]] = {
    MissionStatus.CREATED: frozenset(
        {
            MissionStatus.PLANNING,
            MissionStatus.READY,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.HANDOFF_REQUIRED,
            MissionStatus.PAUSED,
            MissionStatus.CANCELLED,
            MissionStatus.FAILED,
        }
    ),
    MissionStatus.PLANNING: frozenset(
        {
            MissionStatus.RETRYING,
            MissionStatus.READY,
            MissionStatus.PAUSED,
            MissionStatus.WAITING_FOR_PROVIDER,
            MissionStatus.HANDOFF_REQUIRED,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.FAILED,
            MissionStatus.CANCELLED,
        }
    ),
    MissionStatus.READY: frozenset(
        {
            MissionStatus.RUNNING,
            MissionStatus.PAUSED,
            MissionStatus.WAITING_FOR_PROVIDER,
            MissionStatus.HANDOFF_REQUIRED,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.CANCELLED,
            MissionStatus.FAILED,
        }
    ),
    MissionStatus.RUNNING: frozenset(
        {
            MissionStatus.TESTING,
            MissionStatus.VERIFYING,
            MissionStatus.RETRYING,
            MissionStatus.PAUSED,
            MissionStatus.WAITING_FOR_PROVIDER,
            MissionStatus.HANDOFF_REQUIRED,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.FAILED,
            MissionStatus.CANCELLED,
        }
    ),
    MissionStatus.TESTING: frozenset(
        {
            MissionStatus.REVIEWING,
            MissionStatus.CORRECTING,
            MissionStatus.VERIFYING,
            MissionStatus.RETRYING,
            MissionStatus.PAUSED,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.FAILED,
            MissionStatus.CANCELLED,
        }
    ),
    MissionStatus.REVIEWING: frozenset(
        {
            MissionStatus.RETRYING,
            MissionStatus.VERIFYING,
            MissionStatus.CORRECTING,
            MissionStatus.PAUSED,
            MissionStatus.WAITING_FOR_PROVIDER,
            MissionStatus.HANDOFF_REQUIRED,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.FAILED,
            MissionStatus.CANCELLED,
        }
    ),
    MissionStatus.CORRECTING: frozenset(
        {
            MissionStatus.RUNNING,
            MissionStatus.TESTING,
            MissionStatus.VERIFYING,
            MissionStatus.RETRYING,
            MissionStatus.PAUSED,
            MissionStatus.WAITING_FOR_PROVIDER,
            MissionStatus.HANDOFF_REQUIRED,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.FAILED,
            MissionStatus.CANCELLED,
        }
    ),
    MissionStatus.VERIFYING: frozenset(
        {
            MissionStatus.WAITING_FOR_PROVIDER,
            MissionStatus.COMPLETE,
            MissionStatus.CORRECTING,
            MissionStatus.TESTING,
            MissionStatus.REVIEWING,
            MissionStatus.RETRYING,
            MissionStatus.PAUSED,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.FAILED,
            MissionStatus.CANCELLED,
        }
    ),
    MissionStatus.RETRYING: frozenset(
        {
            MissionStatus.RUNNING,
            MissionStatus.PLANNING,
            MissionStatus.TESTING,
            MissionStatus.REVIEWING,
            MissionStatus.WAITING_FOR_PROVIDER,
            MissionStatus.HANDOFF_REQUIRED,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.PAUSED,
            MissionStatus.FAILED,
            MissionStatus.CANCELLED,
        }
    ),
    MissionStatus.PAUSED: frozenset(
        {
            MissionStatus.PLANNING,
            MissionStatus.READY,
            MissionStatus.RUNNING,
            MissionStatus.VERIFYING,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.CANCELLED,
            MissionStatus.FAILED,
        }
    ),
    MissionStatus.WAITING_FOR_PROVIDER: frozenset(
        {
            MissionStatus.RUNNING,
            MissionStatus.PLANNING,
            MissionStatus.RETRYING,
            MissionStatus.PAUSED,
            MissionStatus.HANDOFF_REQUIRED,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.FAILED,
            MissionStatus.CANCELLED,
        }
    ),
    MissionStatus.HANDOFF_REQUIRED: frozenset(
        {
            MissionStatus.VERIFYING,
            MissionStatus.READY,
            MissionStatus.RUNNING,
            MissionStatus.PAUSED,
            MissionStatus.HUMAN_REQUIRED,
            MissionStatus.FAILED,
            MissionStatus.CANCELLED,
        }
    ),
    MissionStatus.HUMAN_REQUIRED: frozenset(
        {
            MissionStatus.READY,
            MissionStatus.RUNNING,
            MissionStatus.PAUSED,
            MissionStatus.VERIFYING,
            MissionStatus.FAILED,
            MissionStatus.CANCELLED,
        }
    ),
    MissionStatus.COMPLETE: frozenset(),
    MissionStatus.FAILED: frozenset({MissionStatus.RETRYING, MissionStatus.READY}),
    MissionStatus.CANCELLED: frozenset(),
}


class MissionTaskStatus(StrEnum):
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    TESTING = "TESTING"
    REVIEWING = "REVIEWING"
    COMPLETE = "COMPLETE"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    SKIPPED = "SKIPPED"


@dataclass(frozen=True)
class Mission:
    mission_id: str
    objective: str
    repository: str
    branch: str
    allowed_paths: tuple[str, ...]
    risk_policy: str
    budget_eur: float
    authorized_agents: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    recovery_policy: str
    status: MissionStatus
    created_at: str
    updated_at: str
    schema_version: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "objective": self.objective,
            "repository": self.repository,
            "branch": self.branch,
            "allowed_paths": list(self.allowed_paths),
            "risk_policy": self.risk_policy,
            "budget_eur": self.budget_eur,
            "authorized_agents": list(self.authorized_agents),
            "acceptance_criteria": list(self.acceptance_criteria),
            "recovery_policy": self.recovery_policy,
            "status": self.status.value,
            "schema_version": self.schema_version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class MissionTask:
    task_id: str
    mission_id: str
    title: str
    description: str
    status: MissionTaskStatus
    depends_on: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    assigned_agent: str | None = None
    assigned_model: str | None = None
    worktree_path: str | None = None
    attempt: int = 0
    error: str | None = None
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "mission_id": self.mission_id,
            "title": self.title,
            "description": self.description,
            "status": self.status.value,
            "depends_on": list(self.depends_on),
            "allowed_paths": list(self.allowed_paths),
            "assigned_agent": self.assigned_agent,
            "assigned_model": self.assigned_model,
            "worktree_path": self.worktree_path,
            "attempt": self.attempt,
            "error": self.error,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class MissionEvidence:
    evidence_id: str
    mission_id: str
    kind: str
    passed: bool
    summary: str
    details: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "mission_id": self.mission_id,
            "kind": self.kind,
            "passed": self.passed,
            "summary": self.summary,
            "details": self.details,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class MissionCheckpoint:
    checkpoint_id: str
    mission_id: str
    stage: str
    state_snapshot: dict[str, Any]
    git_head_sha: str | None
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "mission_id": self.mission_id,
            "stage": self.stage,
            "state_snapshot": self.state_snapshot,
            "git_head_sha": self.git_head_sha,
            "created_at": self.created_at,
        }
