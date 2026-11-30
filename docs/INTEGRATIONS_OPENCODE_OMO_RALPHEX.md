# OpenCode, Oh-My-OpenAgent & Ralphex Integration Notes

## 1. OpenCode (`anomalyco/opencode`)
- **Role in AGF:** Alternative Execution Harness (`src/agf_orchestrator/adapters/opencode.py`), never replacing `CodexAdapter`.
- **Zero-Cost & Quota:** Configured for local Ollama (`http://127.0.0.1:11434/v1`). When used with ChatGPT Plus, shares the `chatgpt_plus` quota group with `codex-cli` in `ModelRouter`.
- **Capabilities:** Structured JSON event parsing (`sessionID`, `text`), session resume (`--session`), error classification (`recovery.classify_error`).

## 2. Oh-My-OpenAgent (OmO)
- **Evaluated Capabilities:** Specialized sub-roles (`sisyphus`, `explore`, `librarian`, `architect`, `implementer`, `reviewer`), complexity-based model routing, and runtime fallback.
- **Integration (`src/agf_orchestrator/agent_roles.py`):** Implemented natively inside AGF via `RoleDispatcher` + `ModelRouter` (routing `explore`/`librarian` to fast local `TIER_1` models and `architect`/`reviewer` to `TIER_3`), with explicit anti-recursion depth & cycle guards (`DelegationLoopError`) so AGF and OmO/OpenCode never form delegation loops.

## 3. Ralphex (`umputun/ralphex`)
- **Evaluated Capabilities:** Fresh-context per-task Ralph loop, verifiable markdown plan, test validation, stalemate protection (`--review-patience`), incremental commits.
- **Integration (`src/agf_orchestrator/ralph_loop.py`):** Implemented `RalphLoopRunner` as a subordinate loop under `MissionStore` (single source of truth), avoiding competing autonomous loops. Optional `run_ralphex_cli` wrapper is provided if `ralphex` CLI is installed via `umputun/apps` tap.
