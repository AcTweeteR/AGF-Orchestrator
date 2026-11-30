"""Oh-My-OpenAgent (OmO) specialized agent roles with AGF anti-recursion guard."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .model_router import ModelRouter, RoutingDecision, TaskTier


class AgentRoleName(StrEnum):
    SISYPHUS = "sisyphus"  # Main coordinator (subordinate to AGF MissionStore)
    EXPLORE = "explore"  # Fast read-only codebase search
    LIBRARIAN = "librarian"  # Docs & reference lookup
    ARCHITECT = "architect"  # Architecture & deep review
    IMPLEMENTER = "implementer"  # Scoped code changes
    REVIEWER = "reviewer"  # Independent verification


@dataclass(frozen=True)
class AgentRoleSpec:
    role: AgentRoleName
    read_only: bool
    default_tier: TaskTier
    require_tools: bool
    max_delegation_depth: int


DEFAULT_ROLE_SPECS: dict[AgentRoleName, AgentRoleSpec] = {
    AgentRoleName.SISYPHUS: AgentRoleSpec(AgentRoleName.SISYPHUS, False, TaskTier.TIER_3, True, 2),
    AgentRoleName.EXPLORE: AgentRoleSpec(AgentRoleName.EXPLORE, True, TaskTier.TIER_1, True, 0),
    AgentRoleName.LIBRARIAN: AgentRoleSpec(
        AgentRoleName.LIBRARIAN, True, TaskTier.TIER_1, False, 0
    ),
    AgentRoleName.ARCHITECT: AgentRoleSpec(AgentRoleName.ARCHITECT, True, TaskTier.TIER_3, True, 1),
    AgentRoleName.IMPLEMENTER: AgentRoleSpec(
        AgentRoleName.IMPLEMENTER, False, TaskTier.TIER_2, True, 0
    ),
    AgentRoleName.REVIEWER: AgentRoleSpec(AgentRoleName.REVIEWER, True, TaskTier.TIER_3, True, 0),
}


class DelegationLoopError(RuntimeError):
    """Raised when agent delegation exceeds depth or creates a recursive cycle."""


class RoleDispatcher:
    """Routes OmO-style specialized roles through AGF's ModelRouter with anti-recursion."""

    def __init__(self, router: ModelRouter, *, max_depth: int = 2):
        self.router = router
        self.max_depth = max_depth

    def resolve_role(
        self,
        role: AgentRoleName,
        *,
        depth: int = 0,
        call_chain: tuple[str, ...] = (),
        private_repo: bool = True,
        exclude_providers: set[str] | None = None,
    ) -> RoutingDecision:
        if depth > self.max_depth:
            raise DelegationLoopError(f"delegation depth {depth} exceeds max {self.max_depth}")
        if role.value in call_chain and role != AgentRoleName.IMPLEMENTER:
            raise DelegationLoopError(
                f"recursive delegation cycle detected: {call_chain} -> {role.value}"
            )
        spec = DEFAULT_ROLE_SPECS[role]
        return self.router.select(
            tier=spec.default_tier,
            require_tools=spec.require_tools,
            private_repo=private_repo,
            exclude_providers=exclude_providers,
        )
