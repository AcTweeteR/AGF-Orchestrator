# AGF v2 Autonomous Platform Architecture

## Target Lifecycle Flow
`User / AGF Desktop -> MissionStore (SQLite WAL) -> Planner / RoleDispatcher -> ModelRouter (0.00 EUR Fail-Closed) -> Execution Harness (Codex / OpenCode / Ollama / RalphLoopRunner) -> Parallel Worktree Batch -> Tests -> 7-Phase ReviewPipeline -> Reconciler -> Completion Verifier (Objective Gate)`

## Key Modules (`AGF-Orchestrator/src/agf_orchestrator/`)
- `mission_models.py`, `mission_store.py`: Canonical 16-state machine (`CREATED..CANCELLED`), SQLite WAL persistence (`missions.sqlite3`), objective completion verifier, secret redaction, and read-only Markdown/JSON projections (`PLAN.md`, `TASKS.md`, `STATE.json`, `HANDOFF.md`, `TESTS.md`, `DECISIONS.md`, `EVIDENCE.json`).
- `recovery.py`: 14-category error classifier (`ErrorCategory`), `CircuitBreaker` (`CLOSED/OPEN/HALF_OPEN`), and jittered exponential backoff.
- `model_router.py`: `TaskTier` (`TIER_0..TIER_4`), shared quota groups (`chatgpt_plus`, `local_ollama`), fail-closed `0.00 EUR` additional cost gate, privacy gate, historical telemetry, and automatic escalation.
- `adapters/opencode.py`: OpenCode v2.4.1 Execution Harness (`Ollama` + authorized providers, structured JSON session tracking).
- `agent_roles.py`: OmO-inspired specialized roles (`sisyphus`, `explore`, `librarian`, `architect`, `implementer`, `reviewer`) with anti-recursion depth/cycle guard.
- `ralph_loop.py`: Subordinate fresh-context Ralph loop with `review_patience` stalemate detection.
- `antigravity_handoff.py`: ToS-compliant `/goal` prompt + JSON bundle export and result import/reconciliation.
- `parallel_executor.py`: DAG scheduler with disjoint `allowed_paths` locking and isolated Git worktrees.
- `review_pipeline.py`: 7-phase review pipeline enforcing independent reviewer model selection when available.
- `security_guard.py`: Fail-closed command validator, `allowed_paths` enforcement, prompt-injection sanitizer, and secret redaction.
