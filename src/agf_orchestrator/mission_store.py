"""Canonical transactional SQLite store and read-only projections for AGF missions."""

from __future__ import annotations

import fcntl
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence

from .mission_models import (
    ALLOWED_MISSION_TRANSITIONS,
    Mission,
    MissionCheckpoint,
    MissionEvidence,
    MissionStatus,
    MissionTask,
    MissionTaskStatus,
)
from .repo_inventory import extract_verifiable_criteria
from .sqlite_runtime import connect_state

SCHEMA_VERSION = 1

ACTIVE_WORKER_STATUSES = frozenset({"STARTING", "RUNNING", "WAITING", "VERIFYING"})
MISSION_BRANCH_BLOCK = "mission branch must be checked out before autonomous execution"

_SECRET_PATTERNS = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-/+]{8,}"),
    re.compile(
        r"(?i)(api[_-]?key|token|secret|password|authorization)\s*[:=]\s*['\"]?([A-Za-z0-9._\-/+]{6,})['\"]?"
    ),
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
)


class MissionStoreError(RuntimeError):
    """Raised on invalid mission state transitions, missing records, or verification failures."""


def redact_secrets(text: str) -> str:
    """Redact credential-shaped substrings before persisting or exporting."""
    redacted = text
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def _redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [_redact_obj(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _redact_obj(v) for k, v in value.items()}
    return value


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class MissionStore:
    """Canonical SQLite-backed mission lifecycle, memory, and projection exporter."""

    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "missions.sqlite3"
        self._init_db()

    def _connect(self, *, create: bool = False) -> sqlite3.Connection:
        return connect_state(self.db_path, create=create)

    def _init_db(self) -> None:
        with self._connect(create=True) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS missions (
                    mission_id TEXT PRIMARY KEY,
                    objective TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    allowed_paths_json TEXT NOT NULL,
                    risk_policy TEXT NOT NULL,
                    budget_eur REAL NOT NULL DEFAULT 0.0,
                    authorized_agents_json TEXT NOT NULL,
                    acceptance_criteria_json TEXT NOT NULL,
                    recovery_policy TEXT NOT NULL,
                    status TEXT NOT NULL,
                    schema_version INTEGER NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission_tasks (
                    task_id TEXT NOT NULL,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    status TEXT NOT NULL,
                    depends_on_json TEXT NOT NULL,
                    allowed_paths_json TEXT NOT NULL,
                    assigned_agent TEXT,
                    assigned_model TEXT,
                    worktree_path TEXT,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (mission_id, task_id)
                );
                CREATE TABLE IF NOT EXISTS mission_transitions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    from_status TEXT NOT NULL,
                    to_status TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission_checkpoints (
                    checkpoint_id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    stage TEXT NOT NULL,
                    state_snapshot_json TEXT NOT NULL,
                    git_head_sha TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission_evidence (
                    evidence_id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    passed INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission_criteria (
                    criterion_id TEXT NOT NULL,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    description TEXT NOT NULL,
                    mandatory INTEGER NOT NULL DEFAULT 1,
                    linked_task_ids_json TEXT NOT NULL DEFAULT '[]',
                    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'NOT_VERIFIED',
                    verification_note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (mission_id, criterion_id)
                );
                CREATE TABLE IF NOT EXISTS mission_workers (
                    worker_id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    pid INTEGER NOT NULL,
                    process_start_token TEXT NOT NULL,
                    uid INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    current_task_id TEXT,
                    active_provider TEXT,
                    active_model TEXT,
                    wait_reason TEXT,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    fallbacks INTEGER NOT NULL DEFAULT 0,
                    stdout_log_path TEXT,
                    stderr_log_path TEXT,
                    started_at TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL,
                    exit_code INTEGER,
                    last_error TEXT
                );
                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    idem_key TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def create_mission(
        self,
        *,
        objective: str,
        repository: str,
        branch: str = "main",
        allowed_paths: list[str] | tuple[str, ...] = (),
        risk_policy: str = "standard",
        budget_eur: float = 0.0,
        authorized_agents: list[str] | tuple[str, ...] = (
            "codex",
            "ollama",
            "opencode",
            "omniroute",
            "lmstudio",
        ),
        acceptance_criteria: list[str] | tuple[str, ...] = (),
        recovery_policy: str = "bounded_fallback",
        mission_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        initial_tasks: list[dict[str, Any]] | None = None,
        request_key: str | None = None,
        request_fingerprint: str | None = None,
    ) -> Mission:
        if float(budget_eur) != 0.0:
            raise MissionStoreError("additional API budget must be 0.0 EUR (fail-closed)")
        mid = mission_id or f"mission-{uuid.uuid4().hex[:12]}"
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", mid):
            raise MissionStoreError("invalid mission identifier")
        now = _utc_now()
        clean_objective = redact_secrets(objective.strip())
        clean_meta = _redact_obj(metadata or {})
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if request_key:
                cached = conn.execute(
                    "SELECT response_json FROM idempotency_keys WHERE idem_key = ?",
                    (request_key,),
                ).fetchone()
                if cached:
                    receipt = json.loads(cached["response_json"])
                    if receipt["fingerprint"] != request_fingerprint:
                        raise MissionStoreError(
                            "idempotency key reused with a different mission request"
                        )
                    existing = conn.execute(
                        "SELECT * FROM missions WHERE mission_id = ?", (receipt["mission_id"],)
                    ).fetchone()
                    return self._row_to_mission(existing)
            conn.execute(
                """
                INSERT INTO missions (
                    mission_id, objective, repository, branch, allowed_paths_json,
                    risk_policy, budget_eur, authorized_agents_json, acceptance_criteria_json,
                    recovery_policy, status, schema_version, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid,
                    clean_objective,
                    str(repository),
                    str(branch),
                    json.dumps(list(allowed_paths)),
                    risk_policy,
                    0.0,
                    json.dumps(list(authorized_agents)),
                    json.dumps([redact_secrets(c) for c in acceptance_criteria]),
                    recovery_policy,
                    MissionStatus.CREATED.value,
                    SCHEMA_VERSION,
                    json.dumps(clean_meta),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO mission_events (mission_id, event_type, payload_json, created_at)
                VALUES (?, 'MISSION_CREATED', ?, ?)
                """,
                (
                    mid,
                    json.dumps({"objective": clean_objective, "repository": str(repository)}),
                    now,
                ),
            )
            if initial_tasks:
                self._insert_plan_tasks(conn, mid, initial_tasks)
            if request_key:
                conn.execute(
                    "INSERT INTO idempotency_keys "
                    "(idem_key, scope, response_json, created_at) VALUES (?, ?, ?, ?)",
                    (
                        request_key,
                        "v2_mission_create",
                        json.dumps({"mission_id": mid, "fingerprint": request_fingerprint}),
                        now,
                    ),
                )
        return self.get_mission(mid)

    def _row_to_mission(self, row: sqlite3.Row) -> Mission:
        return Mission(
            mission_id=row["mission_id"],
            objective=row["objective"],
            repository=row["repository"],
            branch=row["branch"],
            allowed_paths=tuple(json.loads(row["allowed_paths_json"])),
            risk_policy=row["risk_policy"],
            budget_eur=float(row["budget_eur"]),
            authorized_agents=tuple(json.loads(row["authorized_agents_json"])),
            acceptance_criteria=tuple(json.loads(row["acceptance_criteria_json"])),
            recovery_policy=row["recovery_policy"],
            status=MissionStatus(row["status"]),
            schema_version=int(row["schema_version"]),
            metadata=json.loads(row["metadata_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_mission(self, mission_id: str) -> Mission:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM missions WHERE mission_id = ?", (mission_id,)
            ).fetchone()
        if row is None:
            raise MissionStoreError(f"mission not found: {mission_id}")
        return self._row_to_mission(row)

    @contextmanager
    def mission_lock(self, mission_id: str, *, dispatch: bool = False):
        """Serialize execution or dispatch independently between local interfaces."""
        self.get_mission(mission_id)
        locks = self.state_dir / "locks"
        locks.mkdir(mode=0o700, exist_ok=True)
        suffix = ".dispatch.lock" if dispatch else ".lock"
        with (locks / f"{mission_id}{suffix}").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if dispatch else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
            else:
                yield True

    def enable_auto_execution(self, mission_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE missions SET metadata_json="
                "json_set(metadata_json, '$.auto_execute', json('true')) "
                "WHERE mission_id = ?",
                (mission_id,),
            )

    def touch_heartbeat(self, mission_id: str, *, pid: int | None = None) -> None:
        """Update mission heartbeat timestamp and worker PID in metadata."""
        now = _utc_now()
        with self._connect() as conn:
            if pid is not None:
                conn.execute(
                    "UPDATE missions SET metadata_json=json_set("
                    "metadata_json, '$.heartbeat_at', ?, '$.heartbeat_pid', ?) "
                    "WHERE mission_id = ?",
                    (now, int(pid), mission_id),
                )
            else:
                conn.execute(
                    "UPDATE missions SET metadata_json=json_set("
                    "metadata_json, '$.heartbeat_at', ?) WHERE mission_id = ?",
                    (now, mission_id),
                )

    def list_missions(
        self, *, status: MissionStatus | None = None, limit: int = 50
    ) -> list[Mission]:
        with self._connect() as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM missions WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                    (status.value, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM missions ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_mission(r) for r in rows]

    def verify_completion(self, mission_id: str) -> tuple[bool, list[str]]:
        """Objective completion gate requiring tasks, tests, criteria PASS, and reviews."""
        mission = self.get_mission(mission_id)
        reasons: list[str] = []
        tasks = self.list_tasks(mission_id)
        if not tasks:
            reasons.append("no tasks defined for mission")
        incomplete_tasks = [t.task_id for t in tasks if t.status != MissionTaskStatus.COMPLETE]
        if incomplete_tasks:
            reasons.append(f"incomplete tasks: {', '.join(incomplete_tasks)}")

        evidence = self.list_evidence(mission_id)
        test_evidence = [e for e in evidence if e.kind in {"test", "tests", "verification", "e2e"}]
        if not test_evidence:
            reasons.append("no objective test/verification evidence recorded")
        else:
            latest_by_kind: dict[str, MissionEvidence] = {}
            for e in test_evidence:
                latest_by_kind[e.kind] = e
            failing = [k for k, e in latest_by_kind.items() if not e.passed]
            if failing:
                reasons.append(f"failing verification evidence: {', '.join(failing)}")

        criteria = {c["criterion_id"]: c for c in self.list_criteria(mission_id) if c["mandatory"]}
        by_id = {e.evidence_id: e for e in evidence}
        latest = {e.kind: e for e in evidence}
        expected = extract_verifiable_criteria(mission.objective, mission.acceptance_criteria)
        if not expected:
            reasons.append("mission objective contains no verifiable requirement")
        for item in expected:
            saved = criteria.get(item["criterion_id"])
            if not saved or saved["description"] != redact_secrets(item["description"]):
                reasons.append(f"mandatory criterion {item['criterion_id']} is missing or changed")
        completed_ids = {t.task_id for t in tasks if t.status == MissionTaskStatus.COMPLETE}
        final = latest.get("review_verdict_7")
        final_binding = final.details.get("diff_sha256") if final else None
        for cid, criterion in criteria.items():
            task_ids = set(criterion["linked_task_ids"])
            if criterion["status"] != "PASS":
                reasons.append(
                    f"criterion {cid} is {criterion['status']}: {criterion['description'][:60]}"
                )
            elif (
                not task_ids
                or not task_ids <= completed_ids
                or not any(
                    eid in by_id
                    and by_id[eid].kind == "criterion_verification"
                    and by_id[eid].passed
                    and by_id[eid].details.get("criterion_id") == cid
                    and set(by_id[eid].details.get("task_ids", [])) == task_ids
                    and by_id[eid].details.get("references")
                    and final is not None
                    and by_id[eid].details.get("review_evidence_id") == final.evidence_id
                    and by_id[eid].details.get("diff_sha256") == final_binding
                    for eid in criterion["evidence_ids"]
                )
            ):
                reasons.append(
                    f"criterion {cid} lacks verification tied to its tasks and final review"
                )
        for phase in (1, 2, 3, 4, 5, 7):
            gate = latest.get(f"review_phase_{phase}")
            if not gate or not gate.passed:
                reasons.append(f"mandatory review phase {phase} is missing or failed")
        for phase in (1, 7):
            verdict = latest.get(f"review_verdict_{phase}")
            if (
                not final_binding
                or not verdict
                or not verdict.passed
                or verdict.details.get("execution") != "EXECUTED"
                or verdict.details.get("diff_sha256") != final_binding
                or verdict.details.get("verdict") != "APPROVE"
            ):
                reasons.append(f"independent review phase {phase} lacks binding approval")
        return len(reasons) == 0, reasons

    # --- Acceptance Criteria ---
    def upsert_criterion(
        self,
        mission_id: str,
        *,
        criterion_id: str,
        description: str,
        mandatory: bool = True,
        linked_task_ids: Sequence[str] | list[str] | tuple[str, ...] = (),
        evidence_ids: Sequence[str] | list[str] | tuple[str, ...] = (),
        status: str = "NOT_VERIFIED",
        verification_note: str = "",
    ) -> dict[str, Any]:
        self.get_mission(mission_id)
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mission_criteria (
                    criterion_id, mission_id, description, mandatory,
                    linked_task_ids_json, evidence_ids_json, status, verification_note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mission_id, criterion_id) DO UPDATE SET
                    description=excluded.description,
                    mandatory=excluded.mandatory,
                    linked_task_ids_json=excluded.linked_task_ids_json,
                    evidence_ids_json=excluded.evidence_ids_json,
                    status=excluded.status,
                    verification_note=excluded.verification_note,
                    updated_at=excluded.updated_at
                """,
                (
                    criterion_id,
                    mission_id,
                    redact_secrets(description),
                    1 if mandatory else 0,
                    json.dumps(list(linked_task_ids)),
                    json.dumps(list(evidence_ids)),
                    status,
                    redact_secrets(verification_note),
                    now,
                ),
            )
        return [c for c in self.list_criteria(mission_id) if c["criterion_id"] == criterion_id][0]

    def list_criteria(self, mission_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM mission_criteria WHERE mission_id = ? ORDER BY criterion_id ASC",
                (mission_id,),
            ).fetchall()
        return [
            {
                "criterion_id": r["criterion_id"],
                "mission_id": r["mission_id"],
                "description": r["description"],
                "mandatory": bool(r["mandatory"]),
                "linked_task_ids": json.loads(r["linked_task_ids_json"]),
                "evidence_ids": json.loads(r["evidence_ids_json"]),
                "status": r["status"],
                "verification_note": r["verification_note"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def evaluate_criterion(
        self,
        mission_id: str,
        criterion_id: str,
        *,
        status: str,
        verification_note: str = "",
        linked_task_ids: list[str] | None = None,
        evidence_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        if status not in {"PASS", "FAIL", "BLOCKED", "NOT_VERIFIED"}:
            raise ValueError(f"invalid criterion status: {status}")
        existing = [c for c in self.list_criteria(mission_id) if c["criterion_id"] == criterion_id]
        if not existing:
            raise MissionStoreError(f"criterion not found: {mission_id}/{criterion_id}")
        cur = existing[0]
        return self.upsert_criterion(
            mission_id,
            criterion_id=criterion_id,
            description=cur["description"],
            mandatory=cur["mandatory"],
            linked_task_ids=linked_task_ids
            if linked_task_ids is not None
            else cur["linked_task_ids"],
            evidence_ids=evidence_ids if evidence_ids is not None else cur["evidence_ids"],
            status=status,
            verification_note=verification_note,
        )

    # --- Verified Worker Registry ---
    def register_worker(
        self,
        mission_id: str,
        *,
        worker_id: str,
        pid: int,
        process_start_token: str,
        uid: int,
        status: str = "RUNNING",
        stdout_log_path: str | None = None,
        stderr_log_path: str | None = None,
    ) -> dict[str, Any]:
        self.get_mission(mission_id)
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mission_workers (
                    worker_id, mission_id, pid, process_start_token, uid, status,
                    stdout_log_path, stderr_log_path, started_at, heartbeat_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    pid=excluded.pid,
                    process_start_token=excluded.process_start_token,
                    uid=excluded.uid,
                    status=excluded.status,
                    stdout_log_path=excluded.stdout_log_path,
                    stderr_log_path=excluded.stderr_log_path,
                    heartbeat_at=excluded.heartbeat_at
                """,
                (
                    worker_id,
                    mission_id,
                    int(pid),
                    process_start_token,
                    int(uid),
                    status,
                    stdout_log_path,
                    stderr_log_path,
                    now,
                    now,
                ),
            )
        return self.list_workers(mission_id)[0]

    def update_worker_heartbeat(
        self,
        worker_id: str,
        *,
        status: str | None = None,
        current_task_id: str | None = None,
        active_provider: str | None = None,
        active_model: str | None = None,
        wait_reason: str | None = None,
        attempt: int | None = None,
        fallbacks: int | None = None,
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mission_workers WHERE worker_id = ?", (worker_id,)
            ).fetchone()
            if row is None:
                return
            conn.execute(
                """
                UPDATE mission_workers SET
                    status = ?, current_task_id = ?, active_provider = ?, active_model = ?,
                    wait_reason = ?, attempt = ?, fallbacks = ?, heartbeat_at = ?
                WHERE worker_id = ? AND status IN ('STARTING','RUNNING','WAITING','VERIFYING')
                """,
                (
                    status or row["status"],
                    current_task_id if current_task_id is not None else row["current_task_id"],
                    active_provider if active_provider is not None else row["active_provider"],
                    active_model if active_model is not None else row["active_model"],
                    wait_reason if wait_reason is not None else row["wait_reason"],
                    attempt if attempt is not None else row["attempt"],
                    fallbacks if fallbacks is not None else row["fallbacks"],
                    now,
                    worker_id,
                ),
            )

    def finish_worker(
        self,
        worker_id: str,
        *,
        status: str = "FINISHED",
        exit_code: int | None = None,
        last_error: str | None = None,
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE mission_workers
                SET status = ?, exit_code = ?, last_error = ?, heartbeat_at = ?
                WHERE worker_id = ?
                """,
                (
                    status,
                    exit_code,
                    redact_secrets(last_error) if last_error else None,
                    now,
                    worker_id,
                ),
            )

    def list_workers(self, mission_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if mission_id:
                rows = conn.execute(
                    "SELECT * FROM mission_workers WHERE mission_id = ? ORDER BY started_at DESC",
                    (mission_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM mission_workers ORDER BY started_at DESC LIMIT 100"
                ).fetchall()
        return [dict(r) for r in rows]

    def get_active_worker(self, mission_id: str) -> dict[str, Any] | None:
        for w in self.list_workers(mission_id):
            if w["status"] in ACTIVE_WORKER_STATUSES:
                return w
        return None

    # --- Idempotency ---
    def get_idempotency(self, idem_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT response_json FROM idempotency_keys WHERE idem_key = ?", (idem_key,)
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["response_json"])

    def save_idempotency(self, idem_key: str, scope: str, response: dict[str, Any]) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO idempotency_keys (idem_key, scope, response_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (idem_key, scope, json.dumps(response, ensure_ascii=False), now),
            )

    def transition(
        self,
        mission_id: str,
        to_status: MissionStatus,
        *,
        reason: str = "",
        actor: str = "agf",
    ) -> Mission:
        now = _utc_now()
        clean_reason = redact_secrets(reason)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM missions WHERE mission_id = ?", (mission_id,)
            ).fetchone()
            if row is None:
                raise MissionStoreError(f"mission not found: {mission_id}")
            mission = self._row_to_mission(row)
            if mission.status == to_status:
                return mission
            allowed = ALLOWED_MISSION_TRANSITIONS.get(mission.status, frozenset())
            if to_status not in allowed:
                raise MissionStoreError(
                    f"invalid transition {mission.status.value} -> "
                    f"{to_status.value} for {mission_id}"
                )
            if to_status == MissionStatus.COMPLETE:
                ok, reasons = self.verify_completion(mission_id)
                if not ok:
                    raise MissionStoreError(
                        "cannot transition to COMPLETE without objective evidence: "
                        + "; ".join(reasons)
                    )
            conn.execute(
                "UPDATE missions SET status = ?, updated_at = ? WHERE mission_id = ?",
                (to_status.value, now, mission_id),
            )
            conn.execute(
                """
                INSERT INTO mission_transitions
                (mission_id, from_status, to_status, reason, actor, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (mission_id, mission.status.value, to_status.value, clean_reason, actor, now),
            )
            conn.execute(
                """
                INSERT INTO mission_events (mission_id, event_type, payload_json, created_at)
                VALUES (?, 'TRANSITION', ?, ?)
                """,
                (
                    mission_id,
                    json.dumps(
                        {
                            "from": mission.status.value,
                            "to": to_status.value,
                            "reason": clean_reason,
                            "actor": actor,
                        }
                    ),
                    now,
                ),
            )
        return self.get_mission(mission_id)

    def human_required_reason(self, mission_id: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT reason FROM mission_transitions
                   WHERE mission_id = ? AND to_status = 'HUMAN_REQUIRED'
                   ORDER BY id DESC LIMIT 1""",
                (mission_id,),
            ).fetchone()
        return row["reason"] if row else None

    def _unstarted_branch_block(self, conn: sqlite3.Connection, mission_id: str) -> bool:
        return (
            conn.execute(
                """SELECT 1 FROM missions AS m
               JOIN mission_transitions AS t ON t.id = (
                   SELECT id FROM mission_transitions
                   WHERE mission_id = m.mission_id ORDER BY id DESC LIMIT 1
               )
               WHERE m.mission_id = ? AND m.status = 'HUMAN_REQUIRED'
               AND t.from_status = 'CREATED' AND t.to_status = 'HUMAN_REQUIRED' AND t.reason = ?
               AND NOT EXISTS (SELECT 1 FROM mission_tasks WHERE mission_id = m.mission_id)
               AND NOT EXISTS (SELECT 1 FROM mission_checkpoints WHERE mission_id = m.mission_id)
               AND NOT EXISTS (SELECT 1 FROM mission_evidence WHERE mission_id = m.mission_id)""",
                (mission_id, MISSION_BRANCH_BLOCK),
            ).fetchone()
            is not None
        )

    def can_retarget_branch_block(self, mission_id: str) -> bool:
        with self._connect() as conn:
            return self._unstarted_branch_block(conn, mission_id)

    def retarget_branch_block(self, mission_id: str, branch: str) -> None:
        """Record an owner's new target only for a mission blocked before planning."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._unstarted_branch_block(conn, mission_id):
                raise MissionStoreError("the target branch can only be changed before planning")
            previous = conn.execute(
                "SELECT branch FROM missions WHERE mission_id = ?",
                (mission_id,),
            ).fetchone()["branch"]
            now = _utc_now()
            conn.execute(
                "UPDATE missions SET branch = ?, updated_at = ? WHERE mission_id = ?",
                (branch, now, mission_id),
            )
            event = json.dumps({"from": previous, "to": branch, "actor": "user"})
            conn.execute(
                """INSERT INTO mission_events (mission_id, event_type, payload_json, created_at)
                   VALUES (?, ?, ?, ?)""",
                (mission_id, "BRANCH_CONFIRMED", event, now),
            )

    @staticmethod
    def _insert_plan_tasks(conn: sqlite3.Connection, mid: str, tasks: list[dict[str, Any]]) -> None:
        graph = {task["task_id"]: set(task["depends_on"]) for task in tasks}
        if len(graph) != len(tasks) or any(not key for key in graph):
            raise MissionStoreError("task identifiers must be unique and nonempty")
        remaining = dict(graph)
        while remaining:
            ready = {task for task, deps in remaining.items() if not deps}
            if not ready:
                raise MissionStoreError("task graph contains a cycle or unknown dependency")
            remaining = {
                task: deps - ready for task, deps in remaining.items() if task not in ready
            }
        now = _utc_now()
        conn.executemany(
            """INSERT INTO mission_tasks (
                task_id, mission_id, title, description, status,
                depends_on_json, allowed_paths_json, attempt, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)""",
            [
                (
                    task["task_id"],
                    mid,
                    redact_secrets(task["title"]),
                    redact_secrets(task["description"]),
                    MissionTaskStatus.PENDING.value,
                    json.dumps(task["depends_on"]),
                    json.dumps(task["allowed_paths"]),
                    now,
                )
                for task in tasks
            ],
        )

    def save_plan_tasks(self, mission_id: str, tasks: list[dict[str, Any]]) -> list[MissionTask]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                "SELECT 1 FROM mission_tasks WHERE mission_id = ?", (mission_id,)
            ).fetchone():
                self._insert_plan_tasks(conn, mission_id, tasks)
        return self.list_tasks(mission_id)

    def insert_audit_repairs(
        self, mission_id: str, parent_id: str, evidence_id: str, repairs: list[dict[str, Any]]
    ) -> bool:
        """Atomically insert bounded predecessor tasks, preserving the original DAG."""
        if not repairs or len(repairs) > 24:
            raise MissionStoreError("invalid bounded remediation plan")
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            m = conn.execute(
                "SELECT status FROM missions WHERE mission_id=?", (mission_id,)
            ).fetchone()
            parent = conn.execute(
                "SELECT * FROM mission_tasks WHERE mission_id=? AND task_id=?",
                (mission_id, parent_id),
            ).fetchone()
            if not m or m["status"] != MissionStatus.RUNNING.value or not parent:
                return False
            if parent["status"] not in (
                MissionTaskStatus.PENDING.value,
                MissionTaskStatus.IN_PROGRESS.value,
            ):
                return False
            ev = conn.execute(
                "SELECT details_json FROM mission_evidence WHERE mission_id=? "
                "AND evidence_id=? AND kind='repository_audit' AND passed=1",
                (mission_id, evidence_id),
            ).fetchone()
            if not ev or json.loads(ev["details_json"]).get("task_id") != parent_id:
                raise MissionStoreError("audit remediation requires matching evidence")
            prior = conn.execute(
                "SELECT payload_json FROM mission_events WHERE mission_id=? "
                "AND event_type='AUDIT_REPLAN'",
                (mission_id,),
            ).fetchall()
            history = [json.loads(row[0]) for row in prior]
            if any(row.get("evidence_id") == evidence_id for row in history):
                return False
            if sum(row.get("parent_id") == parent_id for row in history) >= 2:
                return False
            existing = {
                row["task_id"]: set(json.loads(row["depends_on_json"]))
                for row in conn.execute(
                    "SELECT task_id,depends_on_json FROM mission_tasks WHERE mission_id=?",
                    (mission_id,),
                )
            }
            deps = sorted(existing[parent_id])
            new_ids = [r["task_id"] for r in repairs]
            if len(set(new_ids)) != len(new_ids) or any(t in existing for t in new_ids):
                raise MissionStoreError("remediation task collision")
            for r in repairs:
                if not r["allowed_paths"]:
                    raise MissionStoreError("remediation without explicit write scope")
                conn.execute(
                    """INSERT INTO mission_tasks
                    (task_id,mission_id,title,description,status,depends_on_json,allowed_paths_json,attempt,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        r["task_id"],
                        mission_id,
                        redact_secrets(r["title"]),
                        redact_secrets(r["description"]),
                        MissionTaskStatus.PENDING.value,
                        json.dumps(deps),
                        json.dumps(r["allowed_paths"]),
                        0,
                        now,
                    ),
                )
            conn.execute(
                """UPDATE mission_tasks SET depends_on_json=?,status=?,error=NULL,updated_at=?
                WHERE mission_id=? AND task_id=?""",
                (json.dumps(new_ids), MissionTaskStatus.PENDING.value, now, mission_id, parent_id),
            )
            conn.execute(
                """INSERT INTO mission_events (mission_id,event_type,payload_json,created_at)
                VALUES (?,?,?,?)""",
                (
                    mission_id,
                    "AUDIT_REPLAN",
                    json.dumps(
                        {"parent_id": parent_id, "evidence_id": evidence_id, "repair_ids": new_ids}
                    ),
                    now,
                ),
            )
        return True

    def upsert_task(
        self,
        mission_id: str,
        *,
        task_id: str,
        title: str,
        description: str = "",
        status: MissionTaskStatus = MissionTaskStatus.PENDING,
        depends_on: tuple[str, ...] | list[str] = (),
        allowed_paths: tuple[str, ...] | list[str] = (),
        assigned_agent: str | None = None,
        assigned_model: str | None = None,
        worktree_path: str | None = None,
        attempt: int = 0,
        error: str | None = None,
    ) -> MissionTask:
        self.get_mission(mission_id)
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mission_tasks (
                    task_id, mission_id, title, description, status, depends_on_json,
                    allowed_paths_json, assigned_agent, assigned_model, worktree_path,
                    attempt, error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mission_id, task_id) DO UPDATE SET
                    title=excluded.title,
                    description=excluded.description,
                    status=excluded.status,
                    depends_on_json=excluded.depends_on_json,
                    allowed_paths_json=excluded.allowed_paths_json,
                    assigned_agent=excluded.assigned_agent,
                    assigned_model=excluded.assigned_model,
                    worktree_path=excluded.worktree_path,
                    attempt=excluded.attempt,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (
                    task_id,
                    mission_id,
                    redact_secrets(title),
                    redact_secrets(description),
                    status.value,
                    json.dumps(list(depends_on)),
                    json.dumps(list(allowed_paths)),
                    assigned_agent,
                    assigned_model,
                    worktree_path,
                    attempt,
                    redact_secrets(error) if error else None,
                    now,
                ),
            )
        return self.get_task(mission_id, task_id)

    def get_task(self, mission_id: str, task_id: str) -> MissionTask:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mission_tasks WHERE mission_id = ? AND task_id = ?",
                (mission_id, task_id),
            ).fetchone()
        if row is None:
            raise MissionStoreError(f"task not found: {mission_id}/{task_id}")
        return MissionTask(
            task_id=row["task_id"],
            mission_id=row["mission_id"],
            title=row["title"],
            description=row["description"],
            status=MissionTaskStatus(row["status"]),
            depends_on=tuple(json.loads(row["depends_on_json"])),
            allowed_paths=tuple(json.loads(row["allowed_paths_json"])),
            assigned_agent=row["assigned_agent"],
            assigned_model=row["assigned_model"],
            worktree_path=row["worktree_path"],
            attempt=int(row["attempt"]),
            error=row["error"],
            updated_at=row["updated_at"],
        )

    def list_tasks(self, mission_id: str) -> list[MissionTask]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM mission_tasks WHERE mission_id = ? ORDER BY task_id ASC",
                (mission_id,),
            ).fetchall()
        return [
            MissionTask(
                task_id=r["task_id"],
                mission_id=r["mission_id"],
                title=r["title"],
                description=r["description"],
                status=MissionTaskStatus(r["status"]),
                depends_on=tuple(json.loads(r["depends_on_json"])),
                allowed_paths=tuple(json.loads(r["allowed_paths_json"])),
                assigned_agent=r["assigned_agent"],
                assigned_model=r["assigned_model"],
                worktree_path=r["worktree_path"],
                attempt=int(r["attempt"]),
                error=r["error"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    def record_evidence(
        self,
        mission_id: str,
        *,
        kind: str,
        passed: bool,
        summary: str,
        details: dict[str, Any] | None = None,
    ) -> MissionEvidence:
        self.get_mission(mission_id)
        eid = f"ev-{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        clean_summary = redact_secrets(summary)
        clean_details = _redact_obj(details or {})
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mission_evidence
                (evidence_id, mission_id, kind, passed, summary, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    mission_id,
                    kind,
                    1 if passed else 0,
                    clean_summary,
                    json.dumps(clean_details),
                    now,
                ),
            )
        return MissionEvidence(
            evidence_id=eid,
            mission_id=mission_id,
            kind=kind,
            passed=passed,
            summary=clean_summary,
            details=clean_details,
            created_at=now,
        )

    def list_evidence(self, mission_id: str) -> list[MissionEvidence]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM mission_evidence "
                "WHERE mission_id = ? ORDER BY created_at ASC, rowid ASC",
                (mission_id,),
            ).fetchall()
        return [
            MissionEvidence(
                evidence_id=r["evidence_id"],
                mission_id=r["mission_id"],
                kind=r["kind"],
                passed=bool(r["passed"]),
                summary=r["summary"],
                details=json.loads(r["details_json"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def save_checkpoint(
        self,
        mission_id: str,
        *,
        stage: str,
        state_snapshot: dict[str, Any] | None = None,
        git_head_sha: str | None = None,
    ) -> MissionCheckpoint:
        mission = self.get_mission(mission_id)
        cid = f"cp-{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        snapshot = _redact_obj(
            state_snapshot
            if state_snapshot is not None
            else {
                "mission": mission.to_dict(),
                "tasks": [t.to_dict() for t in self.list_tasks(mission_id)],
            }
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mission_checkpoints
                (checkpoint_id, mission_id, stage, state_snapshot_json, git_head_sha, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (cid, mission_id, stage, json.dumps(snapshot), git_head_sha, now),
            )
        return MissionCheckpoint(
            checkpoint_id=cid,
            mission_id=mission_id,
            stage=stage,
            state_snapshot=snapshot,
            git_head_sha=git_head_sha,
            created_at=now,
        )

    def latest_checkpoint(
        self, mission_id: str, *, stage: str | None = None
    ) -> MissionCheckpoint | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM mission_checkpoints
                WHERE mission_id = ? AND (? IS NULL OR stage = ?)
                ORDER BY created_at DESC, rowid DESC LIMIT 1
                """,
                (mission_id, stage, stage),
            ).fetchone()
        if row is None:
            return None
        return MissionCheckpoint(
            checkpoint_id=row["checkpoint_id"],
            mission_id=row["mission_id"],
            stage=row["stage"],
            state_snapshot=json.loads(row["state_snapshot_json"]),
            git_head_sha=row["git_head_sha"],
            created_at=row["created_at"],
        )

    def record_decision(
        self, mission_id: str, *, title: str, rationale: str, actor: str = "agf"
    ) -> None:
        self.get_mission(mission_id)
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mission_decisions (mission_id, title, rationale, actor, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (mission_id, redact_secrets(title), redact_secrets(rationale), actor, now),
            )

    def list_events(self, mission_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT event_type, payload_json, created_at
                FROM mission_events WHERE mission_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (mission_id, limit),
            ).fetchall()
        return [
            {
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"]),
                "created_at": r["created_at"],
            }
            for r in reversed(rows)
        ]

    def export_projections(self, mission_id: str, out_dir: str | Path) -> dict[str, Path]:
        """Export read-only Markdown/JSON projections from canonical SQLite state."""
        mission = self.get_mission(mission_id)
        tasks = self.list_tasks(mission_id)
        evidence = self.list_evidence(mission_id)
        checkpoint = self.latest_checkpoint(mission_id)
        with self._connect() as conn:
            decisions = conn.execute(
                "SELECT title, rationale, actor, created_at "
                "FROM mission_decisions WHERE mission_id = ? ORDER BY id ASC",
                (mission_id,),
            ).fetchall()
            transitions = conn.execute(
                "SELECT from_status, to_status, reason, actor, created_at "
                "FROM mission_transitions WHERE mission_id = ? ORDER BY id ASC",
                (mission_id,),
            ).fetchall()

        target = Path(out_dir)
        target.mkdir(parents=True, exist_ok=True)

        state_payload = {
            "mission": mission.to_dict(),
            "tasks": [t.to_dict() for t in tasks],
            "latest_checkpoint": checkpoint.to_dict() if checkpoint else None,
            "transitions": [dict(r) for r in transitions],
        }
        (target / "STATE.json").write_text(
            json.dumps(state_payload, indent=2, sort_keys=True), encoding="utf-8"
        )
        (target / "EVIDENCE.json").write_text(
            json.dumps([e.to_dict() for e in evidence], indent=2), encoding="utf-8"
        )

        plan_lines = [
            f"# Mission Plan: {mission.mission_id}",
            "",
            f"- **Status:** {mission.status.value}",
            f"- **Repository:** `{mission.repository}` (`{mission.branch}`)",
            f"- **Budget:** {mission.budget_eur:.2f} EUR",
            f"- **Objective:** {mission.objective}",
            "",
            "## Acceptance Criteria",
            *[f"- {c}" for c in (mission.acceptance_criteria or ("(none specified)",))],
            "",
        ]
        (target / "PLAN.md").write_text("\n".join(plan_lines), encoding="utf-8")

        task_lines = [f"# Tasks: {mission.mission_id}", ""]
        for t in tasks:
            mark = "x" if t.status == MissionTaskStatus.COMPLETE else " "
            task_lines.append(
                f"- [{mark}] `{t.task_id}` **{t.title}** ({t.status.value})"
                + (f" — model: `{t.assigned_model}`" if t.assigned_model else "")
            )
        (target / "TASKS.md").write_text("\n".join(task_lines) + "\n", encoding="utf-8")

        test_lines = [f"# Tests & Verification: {mission.mission_id}", ""]
        for e in evidence:
            badge = "PASS" if e.passed else "FAIL"
            test_lines.append(f"- [{badge}] `{e.kind}` ({e.created_at}): {e.summary}")
        (target / "TESTS.md").write_text("\n".join(test_lines) + "\n", encoding="utf-8")

        dec_lines = [f"# Architectural Decisions: {mission.mission_id}", ""]
        for d in decisions:
            dec_lines.append(f"## {d['title']} ({d['created_at']} by {d['actor']})")
            dec_lines.append(d["rationale"])
            dec_lines.append("")
        (target / "DECISIONS.md").write_text("\n".join(dec_lines), encoding="utf-8")

        pending = [t for t in tasks if t.status != MissionTaskStatus.COMPLETE]
        handoff_lines = [
            f"# Handoff Projection: {mission.mission_id}",
            "",
            f"- **Status:** {mission.status.value}",
            f"- **Objective:** {mission.objective}",
            f"- **Allowed Paths:** {', '.join(mission.allowed_paths) or '(unrestricted)'}",
            f"- **Pending Tasks:** {len(pending)}",
            *[f"  - `{t.task_id}`: {t.title} ({t.status.value})" for t in pending],
            "",
        ]
        (target / "HANDOFF.md").write_text("\n".join(handoff_lines), encoding="utf-8")

        return {
            name: target / name
            for name in (
                "STATE.json",
                "EVIDENCE.json",
                "PLAN.md",
                "TASKS.md",
                "TESTS.md",
                "DECISIONS.md",
                "HANDOFF.md",
            )
        }
