"""Intelligent Task-Tier Classifier, Fail-Closed 0-EUR Model Router & Fallback Engine."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any, Sequence
from urllib.request import Request, urlopen

from .recovery import CircuitBreaker, RecoveryAction, classify_error
from .sqlite_runtime import connect_state


def infer_task_type(
    title: str,
    description: str = "",
    allowed_paths: Sequence[str] = (),
) -> str:
    """Classify a task into an evidence-routing task_type category."""
    primary = title.casefold().strip()
    if re.match(r"^(?:correct|repair|fix|corregir|reparar|solucionar)\b", primary):
        return "bugfix_refactor"
    # The task title, not incidental terms in a long inherited objective,
    # determines the operation. Audits are not greenfield coding.
    if re.search(
        r"\b(audit|auditar|auditoría|auditoria|diagnose|diagnosticar|diagnóstico|diagnostico)\b",
        primary,
    ):
        return "repository_audit"
    if re.search(
        r"^(?:conduct|perform|execute|realizar|ejecutar)?\s*(?:independent|independiente|final)?\s*(?:review|revisión|revision)\b",
        primary,
    ):
        return "independent_review"
    paths_low = [p.lower() for p in allowed_paths]
    text_low = f"{title} {description}".lower()
    if any(p.endswith((".ts", ".tsx")) for p in paths_low) or "typescript" in text_low:
        return "typescript"
    if any("e2e" in p or "integration" in p for p in paths_low) or any(
        k in text_low for k in ("integration test", "end-to-end", "e2e")
    ):
        return "integration_test"
    if any(Path(p).name.startswith("test_") or p.startswith("tests/") for p in paths_low) or any(
        k in text_low for k in ("unit test", "pytest", "test suite")
    ):
        return "unit_test"
    if any(
        k in text_low
        for k in ("fix bug", "bug #", "bugfix", "refactor", "legacy", "vulnerability", "proration")
    ):
        return "bugfix_refactor"
    if paths_low and all(p.endswith(".md") for p in paths_low):
        return "docs"
    return "greenfield_code"


class TaskTier(IntEnum):
    TIER_0 = 0  # Deterministic operations (no AI)
    TIER_1 = 1  # Classification, summaries, simple docs, repetitive tasks
    TIER_2 = 2  # Standard coding, refactoring, unit tests, simple bugfixes
    TIER_3 = 3  # Architecture, complex debugging, system integration, deep review
    TIER_4 = 4  # Security, critical changes, complex architecture, high-risk ops


class PrivacyClass(StrEnum):
    LOCAL_ONLY = "local_only"
    SUBSCRIPTION_PRIVATE = "subscription_private"
    PUBLIC_OR_ANONYMIZED = "public_or_anonymized"


@dataclass(frozen=True)
class ProviderCandidate:
    provider_id: str
    adapter: str
    model: str
    quota_group: str
    additional_cost_eur: float | None
    zero_cost_verified: bool
    max_tier: TaskTier
    min_tier: TaskTier = TaskTier.TIER_1
    reasoning_score: float = 0.5
    coding_score: float = 0.5
    tool_capable: bool = True
    context_window: int = 32768
    privacy: PrivacyClass = PrivacyClass.LOCAL_ONLY
    avg_latency_ms: float = 2000.0
    known_quota_remaining: float | None = None  # Never fabricated; None if unknown


@dataclass(frozen=True)
class RoutingDecision:
    tier: TaskTier
    selected: ProviderCandidate | None
    fallback_chain: tuple[ProviderCandidate, ...]
    rejected: tuple[tuple[str, str], ...]
    requires_ai: bool
    reason: str


def classify_task_tier(
    objective: str,
    *,
    risk_policy: str = "standard",
    file_count: int = 1,
    deterministic_command: bool = False,
) -> TaskTier:
    """Classify a task into TIER_0..TIER_4 using objective signals and risk policy."""
    if deterministic_command:
        return TaskTier.TIER_0
    low = (objective or "").lower()
    if risk_policy in {"critical", "security", "high"}:
        return TaskTier.TIER_4
    if re.search(
        r"\b(audit|auditar|auditoría|auditoria|diagnóstico|diagnostico|"
        r"diagnose|deep review|revisión independiente|independent review)\b",
        low,
    ):
        return TaskTier.TIER_3
    if (
        any(
            k in low
            for k in (
                "architecture",
                "refactor system",
                "concurrency",
                "deadlock",
                "integration",
                "deep review",
                "complex debug",
                "vulnerability",
            )
        )
        or file_count > 6
    ):
        return TaskTier.TIER_3
    if any(
        k in low
        for k in (
            "summarize",
            "summary",
            "classify",
            "docstring",
            "readme",
            "changelog",
            "format",
            "lint fix",
        )
    ):
        return TaskTier.TIER_1
    return TaskTier.TIER_2


def default_zero_cost_candidates() -> list[ProviderCandidate]:
    """Return AGF's default 0-EUR additional-cost candidate pool."""
    return [
        ProviderCandidate(
            provider_id="ollama-qwen3.5-9b",
            adapter="ollama",
            model="ollama/qwen3.5:9b-q4_K_M",
            quota_group="local_ollama",
            additional_cost_eur=0.0,
            zero_cost_verified=True,
            min_tier=TaskTier.TIER_1,
            max_tier=TaskTier.TIER_2,
            reasoning_score=0.72,
            coding_score=0.78,
            tool_capable=False,
            context_window=262144,
            privacy=PrivacyClass.LOCAL_ONLY,
            avg_latency_ms=1200.0,
            known_quota_remaining=None,
        ),
        ProviderCandidate(
            provider_id="ollama-qwen3-14b",
            adapter="ollama",
            model="ollama/qwen3:14b",
            quota_group="local_ollama",
            additional_cost_eur=0.0,
            zero_cost_verified=True,
            min_tier=TaskTier.TIER_2,
            max_tier=TaskTier.TIER_3,
            reasoning_score=0.76,
            coding_score=0.72,
            tool_capable=False,
            context_window=40960,
            privacy=PrivacyClass.LOCAL_ONLY,
            avg_latency_ms=45000.0,
            known_quota_remaining=None,
        ),
        ProviderCandidate(
            provider_id="ollama-deepseek-coder-v2-16b",
            adapter="ollama",
            model="ollama/deepseek-coder-v2:16b",
            quota_group="local_ollama",
            additional_cost_eur=0.0,
            zero_cost_verified=True,
            min_tier=TaskTier.TIER_2,
            max_tier=TaskTier.TIER_3,
            reasoning_score=0.70,
            coding_score=0.72,
            tool_capable=False,
            context_window=163840,
            privacy=PrivacyClass.LOCAL_ONLY,
            avg_latency_ms=45000.0,
            known_quota_remaining=None,
        ),
        ProviderCandidate(
            provider_id="opencode-deepseek-free",
            adapter="opencode",
            model="opencode/deepseek-v4.1-flash-free",
            quota_group="opencode_free",
            additional_cost_eur=0.0,
            zero_cost_verified=True,
            min_tier=TaskTier.TIER_1,
            max_tier=TaskTier.TIER_3,
            reasoning_score=0.80,
            coding_score=0.82,
            tool_capable=True,
            context_window=128000,
            privacy=PrivacyClass.PUBLIC_OR_ANONYMIZED,
            avg_latency_ms=1800.0,
            known_quota_remaining=None,
        ),
        ProviderCandidate(
            provider_id="opencode-ollama-9b",
            adapter="opencode",
            model="ollama/qwen3.5:9b-q4_K_M",
            quota_group="local_opencode",
            additional_cost_eur=0.0,
            zero_cost_verified=True,
            min_tier=TaskTier.TIER_1,
            max_tier=TaskTier.TIER_3,
            reasoning_score=0.65,
            coding_score=0.62,
            tool_capable=True,
            context_window=262144,
            privacy=PrivacyClass.LOCAL_ONLY,
            avg_latency_ms=55000.0,
            known_quota_remaining=None,
        ),
        ProviderCandidate(
            provider_id="opencode-ollama-14b",
            adapter="opencode",
            model="ollama/qwen3:14b",
            quota_group="local_opencode",
            additional_cost_eur=0.0,
            zero_cost_verified=True,
            min_tier=TaskTier.TIER_2,
            max_tier=TaskTier.TIER_3,
            reasoning_score=0.76,
            coding_score=0.72,
            tool_capable=True,
            context_window=40960,
            privacy=PrivacyClass.LOCAL_ONLY,
            avg_latency_ms=140700.0,
        ),
        ProviderCandidate(
            provider_id="omniroute-ollama-9b",
            adapter="omniroute",
            model="ollama/qwen3.5:9b-q4_K_M",
            quota_group="omniroute_local",
            additional_cost_eur=0.0,
            zero_cost_verified=True,
            min_tier=TaskTier.TIER_1,
            max_tier=TaskTier.TIER_3,
            reasoning_score=0.72,
            coding_score=0.76,
            tool_capable=False,
            context_window=262144,
            privacy=PrivacyClass.LOCAL_ONLY,
            avg_latency_ms=3200.0,
            known_quota_remaining=None,
        ),
        ProviderCandidate(
            provider_id="codex-cli",
            adapter="codex",
            model="gpt-5.6-sol",
            quota_group="chatgpt_plus",
            additional_cost_eur=0.0,
            zero_cost_verified=True,
            min_tier=TaskTier.TIER_2,
            max_tier=TaskTier.TIER_4,
            reasoning_score=0.95,
            coding_score=0.95,
            tool_capable=True,
            context_window=200000,
            privacy=PrivacyClass.SUBSCRIPTION_PRIVATE,
            avg_latency_ms=4500.0,
            known_quota_remaining=None,
        ),
    ]


class ModelRouter:
    """Multi-factor model router with 0-EUR policy, shared quota groups, and escalation."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        candidates: list[ProviderCandidate] | None = None,
        disabled_providers: set[str] | None = None,
    ):
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "router_stats.sqlite3"
        self._auto_discover = candidates is None
        self.candidates = candidates if candidates is not None else default_zero_cost_candidates()
        self._breakers: dict[str, CircuitBreaker] = {}
        self._quota_exhausted_groups: set[str] = set()
        self._disabled_providers: set[str] = set(disabled_providers or ())
        self._init_db()
        if self._auto_discover:
            self.refresh_dynamic_models()

    def refresh_dynamic_models(
        self, services: dict[str, Any] | None = None
    ) -> list[ProviderCandidate]:
        """Refresh local Ollama and LM Studio candidates while preserving 0-EUR policy."""
        base = default_zero_cost_candidates()
        discovered, installed_ollama = discover_local_candidates(services)
        if installed_ollama is not None:
            base = [
                c
                for c in base
                if not c.model.startswith("ollama/")
                or c.adapter not in {"ollama", "opencode"}
                or c.model.removeprefix("ollama/") in installed_ollama
            ]
        if not shutil.which("opencode"):
            base = [candidate for candidate in base if candidate.adapter != "opencode"]
        seen = {(c.adapter, c.model) for c in base}
        for d in discovered:
            if (d.adapter, d.model) not in seen:
                base.append(d)
                seen.add((d.adapter, d.model))
        self.candidates = base
        return self.candidates

    def disable_provider(self, provider_id: str) -> None:
        self._disabled_providers.add(provider_id)

    def enable_provider(self, provider_id: str) -> None:
        self._disabled_providers.discard(provider_id)

    def _connect(self) -> sqlite3.Connection:
        return connect_state(self.db_path, wal=False, timeout=10.0)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS provider_stats (
                    provider_id TEXT PRIMARY KEY,
                    successes INTEGER NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0,
                    avg_latency_ms REAL NOT NULL DEFAULT 2000.0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_type_stats (
                    provider_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    successes INTEGER NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0,
                    retries INTEGER NOT NULL DEFAULT 0,
                    total_ms REAL NOT NULL DEFAULT 0.0,
                    regressions INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (provider_id, task_type)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS quota_suspensions (
                    quota_group TEXT PRIMARY KEY,
                    suspended_until_epoch REAL NOT NULL,
                    retry_after_seconds REAL,
                    reason TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS provider_verification (
                    provider_id TEXT PRIMARY KEY,
                    adapter TEXT NOT NULL,
                    effective_model TEXT NOT NULL,
                    operational INTEGER NOT NULL,
                    authorized INTEGER NOT NULL,
                    auth_status TEXT NOT NULL,
                    latency_ms REAL NOT NULL,
                    privacy TEXT NOT NULL,
                    additional_cost_eur REAL NOT NULL DEFAULT 0.0,
                    note TEXT NOT NULL DEFAULT '',
                    verified_at REAL NOT NULL
                )
                """
            )

    @staticmethod
    def _extract_retry_after_seconds(error_message: str) -> float | None:
        if not error_message:
            return None
        m = re.search(r"retry_after[=:\s]+(\d+(?:\.\d+)?)s", error_message, re.IGNORECASE)
        if m:
            return float(m.group(1))
        m_ms = re.search(r"retryAfterMs[\"':=\s]+(\d+)", error_message, re.IGNORECASE)
        if m_ms:
            return round(float(m_ms.group(1)) / 1000.0, 2)
        m_min = re.search(
            r"try again in\s+(\d+)\s*(s|sec|seconds|m|min|minutes)", error_message, re.IGNORECASE
        )
        if m_min:
            val = float(m_min.group(1))
            return val * 60.0 if m_min.group(2).lower().startswith("m") else val
        # Codex subscription CLI reports a wall-clock reset rather than a
        # Retry-After header. Its display zone is not explicit: interpret the
        # host's local zone with a conservative one-hour margin.
        reset = re.search(
            r"try again at\s+([A-Za-z]{3})\s+(\d{1,2})(?:st|nd|rd|th)?,\s+"
            r"(\d{4})\s+(\d{1,2}):(\d{2})\s+(AM|PM)",
            error_message,
            re.IGNORECASE,
        )
        if reset:
            months = {
                name.casefold(): i
                for i, name in enumerate(
                    (
                        "Jan",
                        "Feb",
                        "Mar",
                        "Apr",
                        "May",
                        "Jun",
                        "Jul",
                        "Aug",
                        "Sep",
                        "Oct",
                        "Nov",
                        "Dec",
                    ),
                    1,
                )
            }
            month, day, year, hour, minute, period = reset.groups()
            try:
                local_reset = datetime(
                    int(year),
                    months[month.casefold()],
                    int(day),
                    int(hour) % 12 + (12 if period.upper() == "PM" else 0),
                    int(minute),
                )
                seconds = local_reset.timestamp() - time.time() + 3600
                if 0 < seconds <= 7 * 86400:
                    return seconds
            except (KeyError, ValueError, OverflowError):
                pass
        return None

    def suspend_quota_group(
        self,
        quota_group: str,
        *,
        retry_after_seconds: float | None = None,
        reason: str = "quota_exhausted",
    ) -> None:
        now = time.time()
        delay = (
            retry_after_seconds
            if retry_after_seconds is not None and retry_after_seconds > 0
            else 300.0
        )
        until = now + delay
        self._quota_exhausted_groups.add(quota_group)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO quota_suspensions (
                    quota_group, suspended_until_epoch, retry_after_seconds, reason, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(quota_group) DO UPDATE SET
                    suspended_until_epoch=excluded.suspended_until_epoch,
                    retry_after_seconds=excluded.retry_after_seconds,
                    reason=excluded.reason,
                    updated_at=excluded.updated_at
                """,
                (quota_group, until, retry_after_seconds, reason[:300], now),
            )

    def active_quota_suspensions(self) -> list[dict[str, Any]]:
        """Return currently active suspensions and auto-lift expired ones."""
        now = time.time()
        active: list[dict[str, Any]] = []
        expired: list[str] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT quota_group, suspended_until_epoch, "
                "retry_after_seconds, reason FROM quota_suspensions"
            ).fetchall()
            for r in rows:
                qg = r["quota_group"]
                until = float(r["suspended_until_epoch"])
                if now >= until:
                    expired.append(qg)
                else:
                    active.append(
                        {
                            "quota_group": qg,
                            "suspended_until_epoch": until,
                            "remaining_seconds": round(until - now, 1),
                            "retry_after_seconds": r["retry_after_seconds"],
                            "reason": r["reason"],
                        }
                    )
            for qg in expired:
                conn.execute("DELETE FROM quota_suspensions WHERE quota_group = ?", (qg,))
                self._quota_exhausted_groups.discard(qg)
        return active

    def _breaker(self, key: str) -> CircuitBreaker:
        if key not in self._breakers:
            self._breakers[key] = CircuitBreaker(failure_threshold=3, cooldown_seconds=60.0)
        return self._breakers[key]

    def record_outcome(
        self,
        candidate: ProviderCandidate,
        *,
        success: bool,
        latency_ms: float | None = None,
        error_message: str = "",
        http_status: int | None = None,
        task_type: str = "greenfield_code",
        retried: bool = False,
        regression: bool = False,
        transport_failure: bool = True,
    ) -> RecoveryAction | None:
        """Persist success/failure telemetry and update circuit breakers / quota groups."""
        breaker = self._breaker(candidate.provider_id)
        action: RecoveryAction | None = None
        if success:
            breaker.record_success()
        else:
            classified = classify_error(error_message, http_status=http_status)
            action = classified.action
            if transport_failure:
                breaker.record_failure()
            if classified.category.value in {"http_429", "quota_exhausted", "rate_limit"}:
                retry_s = self._extract_retry_after_seconds(error_message)
                self.suspend_quota_group(
                    candidate.quota_group,
                    retry_after_seconds=retry_s,
                    reason=error_message or classified.category.value,
                )

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT successes, failures, avg_latency_ms "
                "FROM provider_stats WHERE provider_id = ?",
                (candidate.provider_id,),
            ).fetchone()
            succ = (row["successes"] if row else 0) + (1 if success else 0)
            fail = (row["failures"] if row else 0) + (0 if success else 1)
            prev_lat = row["avg_latency_ms"] if row else candidate.avg_latency_ms
            new_lat = prev_lat if latency_ms is None else (0.7 * prev_lat + 0.3 * latency_ms)
            conn.execute(
                """
                INSERT INTO provider_stats (provider_id, successes, failures, avg_latency_ms)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider_id) DO UPDATE SET
                    successes=excluded.successes,
                    failures=excluded.failures,
                    avg_latency_ms=excluded.avg_latency_ms
                """,
                (candidate.provider_id, succ, fail, new_lat),
            )
            trow = conn.execute(
                """
                SELECT successes, failures, retries, total_ms, regressions
                FROM task_type_stats WHERE provider_id = ? AND task_type = ?
                """,
                (candidate.provider_id, task_type),
            ).fetchone()
            tsucc = (trow["successes"] if trow else 0) + (1 if success else 0)
            tfail = (trow["failures"] if trow else 0) + (0 if success else 1)
            tret = (trow["retries"] if trow else 0) + (1 if retried else 0)
            tms = (trow["total_ms"] if trow else 0.0) + float(latency_ms or 0.0)
            treg = (trow["regressions"] if trow else 0) + (1 if regression else 0)
            conn.execute(
                """
                INSERT INTO task_type_stats (
                    provider_id, task_type, successes, failures, retries, total_ms, regressions
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_id, task_type) DO UPDATE SET
                    successes=excluded.successes,
                    failures=excluded.failures,
                    retries=excluded.retries,
                    total_ms=excluded.total_ms,
                    regressions=excluded.regressions
                """,
                (candidate.provider_id, task_type, tsucc, tfail, tret, tms, treg),
            )
        return action

    def task_type_performance(self, provider_id: str, task_type: str) -> tuple[float, int, float]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT successes, failures, total_ms "
                "FROM task_type_stats WHERE provider_id=? AND task_type=?",
                (provider_id, task_type),
            ).fetchone()
        count = (row["successes"] + row["failures"]) if row else 0
        return (
            (row["successes"] / count, count, row["total_ms"] / count) if count else (0.75, 0, 0.0)
        )

    def task_type_success_rate(self, provider_id: str, task_type: str) -> tuple[float, int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT successes, failures "
                "FROM task_type_stats WHERE provider_id = ? AND task_type = ?",
                (provider_id, task_type),
            ).fetchone()
        if not row:
            return 0.75, 0
        total = int(row["successes"]) + int(row["failures"])
        if total == 0:
            return 0.75, 0
        return int(row["successes"]) / total, total

    def efficiency_report(self) -> dict[str, Any]:
        """Return per-provider and per-task-type historical efficiency telemetry."""
        with self._connect() as conn:
            prows = conn.execute(
                "SELECT provider_id, successes, failures, avg_latency_ms "
                "FROM provider_stats ORDER BY provider_id"
            ).fetchall()
            trows = conn.execute(
                """
                SELECT provider_id, task_type, successes, failures, retries, total_ms, regressions
                FROM task_type_stats ORDER BY provider_id, task_type
                """
            ).fetchall()
        providers = []
        for r in prows:
            total = int(r["successes"]) + int(r["failures"])
            providers.append(
                {
                    "provider_id": r["provider_id"],
                    "successes": int(r["successes"]),
                    "failures": int(r["failures"]),
                    "success_rate": round(int(r["successes"]) / total, 4) if total else 0.0,
                    "avg_latency_ms": round(float(r["avg_latency_ms"]), 1),
                }
            )
        by_task_type = []
        for r in trows:
            total = int(r["successes"]) + int(r["failures"])
            by_task_type.append(
                {
                    "provider_id": r["provider_id"],
                    "task_type": r["task_type"],
                    "successes": int(r["successes"]),
                    "failures": int(r["failures"]),
                    "retries": int(r["retries"]),
                    "regressions": int(r["regressions"]),
                    "success_rate": round(int(r["successes"]) / total, 4) if total else 0.0,
                    "avg_ms": round(float(r["total_ms"]) / total, 1) if total else 0.0,
                }
            )
        return {
            "additional_cost_eur": 0.0,
            "providers": providers,
            "by_task_type": by_task_type,
            "quota_alerts": self.active_quota_suspensions(),
            "disabled_providers": sorted(self._disabled_providers),
        }

    def success_rate(self, provider_id: str) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT successes, failures FROM provider_stats WHERE provider_id = ?",
                (provider_id,),
            ).fetchone()
        if not row or (row["successes"] + row["failures"]) == 0:
            return 0.75  # neutral prior
        return row["successes"] / (row["successes"] + row["failures"])

    def reset_quota_group(self, quota_group: str) -> None:
        self._quota_exhausted_groups.discard(quota_group)
        with self._connect() as conn:
            conn.execute("DELETE FROM quota_suspensions WHERE quota_group = ?", (quota_group,))

    def select(
        self,
        *,
        tier: TaskTier,
        require_tools: bool = False,
        min_context: int = 8192,
        private_repo: bool = True,
        exclude_providers: set[str] | None = None,
        task_type: str | None = None,
        manual_provider_id: str | None = None,
    ) -> RoutingDecision:
        if tier == TaskTier.TIER_0:
            return RoutingDecision(
                tier=tier,
                selected=None,
                fallback_chain=(),
                rejected=(),
                requires_ai=False,
                reason="TIER_0 deterministic operation requires no AI model",
            )

        active_suspensions = {s["quota_group"]: s for s in self.active_quota_suspensions()}
        excluded = exclude_providers or set()
        scored: list[tuple[float, ProviderCandidate]] = []
        rejected: list[tuple[str, str]] = []

        local_only = os.environ.get("AGF_LOCAL_ONLY") == "1"
        for c in self.candidates:
            isolated_opencode = (
                c.adapter == "opencode"
                and c.privacy == PrivacyClass.LOCAL_ONLY
                and c.model.startswith("ollama/")
            )
            if local_only and c.adapter not in {"ollama", "lmstudio"} and not isolated_opencode:
                rejected.append((c.provider_id, "local_only_runtime"))
                continue
            # 1. Fail-closed 0 EUR additional cost gate
            if not c.zero_cost_verified or c.additional_cost_eur != 0.0:
                rejected.append((c.provider_id, "cost_policy_denied"))
                continue
            if c.adapter == "omniroute" and not c.model.startswith(("ollama/", "ollama-local/")):
                rejected.append((c.provider_id, "unverified_indirect_provider"))
                continue
            if c.provider_id in self._disabled_providers:
                rejected.append((c.provider_id, "policy_disabled"))
                continue
            if c.provider_id in excluded:
                rejected.append((c.provider_id, "excluded"))
                continue
            if c.quota_group in self._quota_exhausted_groups or c.quota_group in active_suspensions:
                rejected.append((c.provider_id, f"quota_group_exhausted:{c.quota_group}"))
                continue
            if not self._breaker(c.provider_id).allow_request():
                rejected.append((c.provider_id, "circuit_open"))
                continue
            if private_repo and c.privacy == PrivacyClass.PUBLIC_OR_ANONYMIZED:
                rejected.append((c.provider_id, "privacy_denied_for_private_repo"))
                continue
            if require_tools and not c.tool_capable:
                rejected.append((c.provider_id, "tools_required"))
                continue
            if c.context_window < min_context:
                rejected.append((c.provider_id, "context_window_too_small"))
                continue
            is_manual = _matches_manual(c, manual_provider_id)
            if not is_manual and (tier > c.max_tier or tier < c.min_tier):
                rejected.append((c.provider_id, f"tier_mismatch:{tier.name}"))
                continue

            hist = self.success_rate(c.provider_id)
            if task_type:
                tt_rate, tt_n = self.task_type_success_rate(c.provider_id, task_type)
                if tt_n >= 1:
                    hist = 0.3 * hist + 0.7 * tt_rate
            else:
                tt_rate, tt_n = hist, 0

            cap = 0.5 * c.coding_score + 0.5 * c.reasoning_score
            # Prefer local zero-footprint models on TIER_1/TIER_2
            # unless task_type evidence shows struggles.
            local_bonus = (
                0.12 if (c.privacy == PrivacyClass.LOCAL_ONLY and tier <= TaskTier.TIER_2) else 0.0
            )
            efficiency_adj = 0.0
            if task_type and tt_n >= 2 and tt_rate < 0.45:
                efficiency_adj -= 0.55
            if (
                task_type in {"bugfix_refactor", "integration_test", "typescript"}
                and c.coding_score >= 0.80
            ):
                efficiency_adj += 0.25
            latency_penalty = min(0.15, c.avg_latency_ms / 40000.0)
            manual_bonus = 10.0 if is_manual else 0.0
            score = (
                manual_bonus
                + (0.45 * cap)
                + (0.35 * hist)
                + local_bonus
                + efficiency_adj
                - latency_penalty
            )
            scored.append((score, c))

        scored.sort(key=lambda item: item[0], reverse=True)
        chain = tuple(c for _, c in scored)
        if not chain:
            return RoutingDecision(
                tier=tier,
                selected=None,
                fallback_chain=(),
                rejected=tuple(rejected),
                requires_ai=True,
                reason="no eligible 0-EUR provider available",
            )
        return RoutingDecision(
            tier=tier,
            selected=chain[0],
            fallback_chain=chain,
            rejected=tuple(rejected),
            requires_ai=True,
            reason=f"selected {chain[0].provider_id} for {tier.name}",
        )

    def escalate(
        self,
        *,
        current_tier: TaskTier,
        failed_provider_id: str,
        require_tools: bool = False,
        min_context: int = 8192,
        private_repo: bool = True,
        exclude_providers: set[str] | None = None,
    ) -> RoutingDecision:
        """Escalate to a higher-tier or alternative provider after model failure."""
        next_tier = TaskTier(min(int(TaskTier.TIER_4), int(current_tier) + 1))
        excluded = {failed_provider_id} | (exclude_providers or set())
        decision = self.select(
            tier=next_tier,
            require_tools=require_tools,
            min_context=min_context,
            private_repo=private_repo,
            exclude_providers=excluded,
        )
        if decision.selected is not None:
            return decision
        return self.select(
            tier=current_tier,
            require_tools=require_tools,
            min_context=min_context,
            private_repo=private_repo,
            exclude_providers=excluded,
        )

    def verify_providers_functional(self) -> list[dict[str, Any]]:
        """Run real non-destructive functional probes on configured providers (0.00 EUR only)."""
        import shutil
        import subprocess

        services = probe_local_services(timeout=1.5)
        self.refresh_dynamic_models(services)
        results: list[dict[str, Any]] = []
        now = time.time()

        codex_bin = shutil.which("codex")
        codex_auth = "missing"
        if codex_bin:
            try:
                p = subprocess.run(
                    [codex_bin, "login", "status"], capture_output=True, text=True, timeout=4.0
                )
                codex_auth = (p.stdout or p.stderr or "ok").strip()[:80]
            except Exception as exc:
                codex_auth = f"error:{exc}"

        opencode_bin = shutil.which("opencode")
        for c in self.candidates:
            t0 = time.monotonic()
            operational = False
            authorized = (
                c.zero_cost_verified
                and c.additional_cost_eur == 0.0
                and c.provider_id not in self._disabled_providers
            )
            auth_status = "local_no_auth" if c.privacy == PrivacyClass.LOCAL_ONLY else "unknown"
            note = ""

            if not authorized:
                note = "provider_policy_denied"
            elif c.adapter == "ollama":
                bare = c.model.removeprefix("ollama/")
                if services.get("ollama", {}).get("healthy") and bare in (
                    services["ollama"].get("models") or []
                ):
                    try:
                        req = Request(
                            "http://127.0.0.1:11434/api/chat",
                            data=json.dumps(
                                {
                                    "model": bare,
                                    "messages": [
                                        {"role": "user", "content": "Return only the number 42."}
                                    ],
                                    "stream": False,
                                    "think": False,
                                    "keep_alive": 0,
                                    "options": {"num_predict": 12, "temperature": 0},
                                }
                            ).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                        )
                        with urlopen(req, timeout=25.0) as resp:
                            sample = json.load(resp)
                        operational = (
                            sample.get("model") == bare
                            and sample.get("message", {}).get("content", "").strip() == "42"
                        )
                        note = (
                            "real_inference_ok" if operational else "inference_response_unverified"
                        )
                    except Exception as exc:
                        note = str(exc)[:120]
                else:
                    note = "ollama_model_not_loaded"
            elif c.adapter == "lmstudio":
                bare = c.model.removeprefix("lmstudio/")
                if services.get("lmstudio", {}).get("healthy") and bare in (
                    services["lmstudio"].get("models") or []
                ):
                    try:
                        request = Request(
                            "http://127.0.0.1:1234/v1/chat/completions",
                            data=json.dumps(
                                {
                                    "model": bare,
                                    "messages": [
                                        {"role": "user", "content": "Return only the number 42."}
                                    ],
                                    "max_tokens": 12,
                                    "temperature": 0,
                                    "stream": False,
                                }
                            ).encode(),
                            headers={"Content-Type": "application/json"},
                        )
                        with urlopen(request, timeout=25) as response:
                            sample = json.load(response)
                        operational = (
                            sample.get("model") == bare
                            and sample["choices"][0]["message"]["content"].strip() == "42"
                        )
                        note = "VERIFIED_OPERATIONAL" if operational else "INTEGRATION_ERROR"
                    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
                        note = "INTEGRATION_ERROR"
                else:
                    note = "OPTIONAL_OFFLINE"
            elif c.adapter == "codex":
                auth_status = codex_auth
                authorized = bool(codex_bin and "chatgpt" in codex_auth.lower())
                note = (
                    "subscription_authenticated_inference_pending"
                    if authorized
                    else "subscription_auth_unverified"
                )
            elif c.adapter == "opencode":
                auth_status = "cli_installed" if opencode_bin else "missing"
                note = (
                    "opencode_cli_ready_inference_pending" if opencode_bin else "opencode_missing"
                )
            elif c.adapter == "omniroute":
                auth_status = "omniroute_local"
                if not c.model.startswith(("ollama/", "ollama-local/")):
                    authorized = False
                note = (
                    "omniroute_endpoint_ok_inference_pending"
                    if services.get("omniroute", {}).get("healthy")
                    else "omniroute_unverified_or_offline"
                )

            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            row = {
                "provider_id": c.provider_id,
                "adapter": c.adapter,
                "effective_model": c.model,
                "operational": operational,
                "authorized": authorized,
                "auth_status": auth_status,
                "latency_ms": latency_ms,
                "privacy": c.privacy.value,
                "additional_cost_eur": 0.0,
                "note": note,
            }
            results.append(row)
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO provider_verification (
                        provider_id, adapter, effective_model, operational, authorized,
                        auth_status, latency_ms, privacy, additional_cost_eur, note, verified_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(provider_id) DO UPDATE SET
                        adapter=excluded.adapter, effective_model=excluded.effective_model,
                        operational=excluded.operational, authorized=excluded.authorized,
                        auth_status=excluded.auth_status, latency_ms=excluded.latency_ms,
                        privacy=excluded.privacy, note=excluded.note,
                        verified_at=excluded.verified_at
                    """,
                    (
                        c.provider_id,
                        c.adapter,
                        c.model,
                        1 if operational else 0,
                        1 if authorized else 0,
                        auth_status,
                        latency_ms,
                        c.privacy.value,
                        0.0,
                        note,
                        now,
                    ),
                )
        if not any(row["adapter"] == "lmstudio" for row in results):
            results.append(
                {
                    "provider_id": "lmstudio",
                    "adapter": "lmstudio",
                    "effective_model": None,
                    "operational": False,
                    "authorized": False,
                    "auth_status": "local_no_auth",
                    "privacy": PrivacyClass.LOCAL_ONLY.value,
                    "additional_cost_eur": 0.0,
                    "latency_ms": 0.0,
                    "note": "OPTIONAL_OFFLINE",
                }
            )
        claude = shutil.which("claude")
        claude_status = "OPTIONAL_OFFLINE"
        if claude:
            from .security_guard import build_sanitized_env

            try:
                probe = subprocess.run(
                    [claude, "auth", "status"],
                    env=build_sanitized_env(),
                    capture_output=True,
                    text=True,
                    timeout=4,
                )
                session = json.loads(probe.stdout)
                claude_status = (
                    "AUTH_REQUIRED" if session.get("loggedIn") is False else "EXTERNAL_UNAVAILABLE"
                )
            except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
                claude_status = "INTEGRATION_ERROR"
        results.append(
            {
                "provider_id": "claude-cli",
                "adapter": "claude",
                "effective_model": None,
                "operational": False,
                "authorized": False,
                "auth_status": claude_status,
                "privacy": PrivacyClass.PUBLIC_OR_ANONYMIZED.value,
                "additional_cost_eur": 0.0,
                "latency_ms": 0.0,
                "note": claude_status,
            }
        )
        return results


_EMBEDDING_MODEL_SUBSTRINGS = (
    "embed",
    "bge-",
    "nomic-embed",
    "mxbai-embed",
    "snowflake-arctic-embed",
    "all-minilm",
)


def _is_embedding_model(name: str) -> bool:
    low = (name or "").lower()
    return any(tok in low for tok in _EMBEDDING_MODEL_SUBSTRINGS)


def _matches_manual(c: ProviderCandidate, manual_id: str | None) -> bool:
    if not manual_id:
        return False
    m = manual_id.strip()
    if not m or m.lower() == "auto":
        return False
    return (
        m == c.provider_id
        or m == c.model
        or c.model.endswith(f"/{m}")
        or c.model.startswith(f"ollama/{m}")
        or (m == "codex" and c.adapter == "codex")
        or (m == "opencode" and c.adapter == "opencode")
    )


def discover_local_candidates(
    services: dict[str, Any] | None = None,
) -> tuple[list[ProviderCandidate], set[str] | None]:
    """Build 0-EUR local ProviderCandidates from live Ollama & LM Studio model lists."""
    svc = services if services is not None else probe_local_services(timeout=0.8)
    discovered: list[ProviderCandidate] = []
    installed_ollama: set[str] | None = None

    ollama_info = svc.get("ollama") or {}
    if ollama_info.get("healthy"):
        installed_ollama = {str(m) for m in (ollama_info.get("models") or []) if m}
        for tag in sorted(installed_ollama):
            if _is_embedding_model(tag):
                continue
            low = tag.lower()
            slug = re.sub(r"[^a-z0-9._-]+", "-", low).strip("-")
            is_larger = any(tok in low for tok in ("14b", "16b", "22b", "27b", "30b", "32b", "70b"))
            is_coder = "coder" in low
            discovered.append(
                ProviderCandidate(
                    provider_id=f"ollama-{slug}",
                    adapter="ollama",
                    model=f"ollama/{tag}",
                    quota_group="local_ollama",
                    additional_cost_eur=0.0,
                    zero_cost_verified=True,
                    min_tier=TaskTier.TIER_1,
                    max_tier=TaskTier.TIER_3 if is_larger else TaskTier.TIER_2,
                    reasoning_score=0.76 if is_larger else 0.70,
                    coding_score=(0.78 if is_coder else 0.74)
                    if is_larger
                    else (0.76 if is_coder else 0.72),
                    tool_capable=False,
                    context_window=65536,
                    privacy=PrivacyClass.LOCAL_ONLY,
                    avg_latency_ms=18000.0 if is_larger else 2500.0,
                    known_quota_remaining=None,
                )
            )

    lm_info = svc.get("lmstudio") or {}
    if lm_info.get("healthy"):
        for mid in sorted({str(m) for m in (lm_info.get("models") or []) if m}):
            if _is_embedding_model(mid):
                continue
            slug = re.sub(r"[^a-z0-9._-]+", "-", mid.lower()).strip("-")
            discovered.append(
                ProviderCandidate(
                    provider_id=f"lmstudio-{slug}",
                    adapter="lmstudio",
                    model=f"lmstudio/{mid}",
                    quota_group="local_lmstudio",
                    additional_cost_eur=0.0,
                    zero_cost_verified=True,
                    min_tier=TaskTier.TIER_1,
                    max_tier=TaskTier.TIER_3,
                    reasoning_score=0.75,
                    coding_score=0.78,
                    tool_capable=False,
                    context_window=32768,
                    privacy=PrivacyClass.LOCAL_ONLY,
                    avg_latency_ms=4000.0,
                    known_quota_remaining=None,
                )
            )

    return discovered, installed_ollama


def probe_local_services(
    *,
    ollama_url: str = "http://127.0.0.1:11434",
    omniroute_url: str = "http://127.0.0.1:20128",
    lmstudio_url: str = "http://127.0.0.1:1234",
    timeout: float = 2.0,
) -> dict[str, Any]:
    """Probe local Ollama, LM Studio, and OmniRoute health endpoints (read-only)."""
    result: dict[str, Any] = {
        "ollama": {"healthy": False, "models": []},
        "lmstudio": {"healthy": False, "models": []},
        "omniroute": {"healthy": False},
    }
    try:
        req = Request(f"{ollama_url.rstrip('/')}/api/tags")
        with urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
            models = [m.get("name") for m in data.get("models", []) if isinstance(m, dict)]
            result["ollama"] = {"healthy": True, "models": models}
    except Exception as exc:
        result["ollama"] = {"healthy": False, "models": [], "error": str(exc)}

    try:
        req = Request(f"{lmstudio_url.rstrip('/')}/v1/models")
        with urlopen(req, timeout=min(timeout, 0.6)) as resp:
            data = json.load(resp)
            models = [
                m.get("id") for m in data.get("data", []) if isinstance(m, dict) and m.get("id")
            ]
            result["lmstudio"] = {"healthy": True, "models": models}
    except Exception as exc:
        result["lmstudio"] = {"healthy": False, "models": [], "error": str(exc)}

    try:
        req = Request(f"{omniroute_url.rstrip('/')}/api/health")
        with urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
            result["omniroute"] = {"healthy": data.get("status") == "ok", "raw": data}
    except Exception as exc:
        result["omniroute"] = {"healthy": False, "error": str(exc)}

    return result
