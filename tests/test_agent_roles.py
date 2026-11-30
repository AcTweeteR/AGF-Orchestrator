"""Tests for OmO-inspired RoleDispatcher and anti-recursion guards."""

from __future__ import annotations

from pathlib import Path

import pytest

from agf_orchestrator.agent_roles import (
    AgentRoleName,
    DelegationLoopError,
    RoleDispatcher,
)
from agf_orchestrator.model_router import ModelRouter


def test_role_dispatcher_routing_and_anti_recursion(tmp_path: Path) -> None:
    router = ModelRouter(tmp_path)
    disp = RoleDispatcher(router, max_depth=2)

    explore_dec = disp.resolve_role(AgentRoleName.EXPLORE, depth=0)
    assert explore_dec.selected is not None
    assert explore_dec.selected.quota_group == "local_ollama"

    with pytest.raises(DelegationLoopError, match="exceeds max"):
        disp.resolve_role(AgentRoleName.LIBRARIAN, depth=3)

    with pytest.raises(DelegationLoopError, match="recursive delegation"):
        disp.resolve_role(AgentRoleName.SISYPHUS, depth=1, call_chain=("sisyphus",))
