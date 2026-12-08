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
    # Explore actually requires a tool harness. A direct text completion
    # endpoint is not such a harness, regardless of the model's capabilities.
    assert explore_dec.selected.adapter == "opencode"
    assert explore_dec.selected.model.startswith("ollama/")
    assert explore_dec.selected.tool_capable
    assert all(c.tool_capable for c in explore_dec.fallback_chain)

    with pytest.raises(DelegationLoopError, match="exceeds max"):
        disp.resolve_role(AgentRoleName.LIBRARIAN, depth=3)

    with pytest.raises(DelegationLoopError, match="recursive delegation"):
        disp.resolve_role(AgentRoleName.SISYPHUS, depth=1, call_chain=("sisyphus",))
