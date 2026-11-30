# AGF v2 Recovery & Rollback Procedure

## 1. Pre-Goal Backup
- State snapshot saved at `~/.agf-orchestrator/backup-pre-goal-20261126/` (`policy-state.sqlite3`, `projects.json`, `sessions/`).

## 2. Git Rollback
- All AGF v2 changes live on dedicated feature branches:
  - `AGF-Orchestrator`: `feat/agf-v2-autonomous-platform-20261126` (branched from `main` @ `6928b15`)
  - `AGF-Desktop`: `feat/agf-v2-desktop-platform-20261126` (branched from `fix/audit-static-quality-20261105` @ `32e302c`)
- To roll back completely: `git checkout main` (Orchestrator) or `git checkout fix/audit-static-quality-20261105` (Desktop).

## 3. Mission Recovery
- Canonical mission state is stored in `missions.sqlite3` (WAL mode) with periodic `mission_checkpoints`.
- On service restart or crash, `MissionStore(state_dir)` reloads persisted missions and resumes from `latest_checkpoint(mission_id)`.
